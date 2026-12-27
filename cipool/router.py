"""Billing router: per owner, pick hosted vs fleet and write CI_RUNNER only when it changes."""
import copy, datetime, itertools, json, math, os, threading, time, uuid
from dataclasses import dataclass
from .github import GHError, RateLimited, WriteRefused
from .machines import machine_allows, machine_labels, measures_headroom, supports_runner
from . import kubernetes  # noqa: F401  registers the Kubernetes backend that measures_headroom reads
from . import telemetry, usage as usage_ledger

HOSTED = '"ubuntu-latest"'
FLEET_DEFAULT = ["self-hosted", "fleet"]
# Where a repository goes once its account's allowance is spent and no worker that can serve it is online.
#   always:     the pool; jobs queue until a worker returns ("queued beats blocked", the default)
#   if-enabled: the pool only while an enabled worker with slots could serve the repository; otherwise hosted, so
#               jobs do not wait for runners that will never start
#   never:      hosted whenever no eligible worker is online
# Hosted after the allowance is spent either fails (no Actions budget) or bills the account, so leaving "always" is
# an explicit operator choice, never a default.
POOL_WITHOUT_WORKER = "pool_without_worker"
POOL_WITHOUT_WORKER_MODES = ("always", "if-enabled", "never")
ROUTING_DEFAULTS = {POOL_WITHOUT_WORKER: "always"}
# Share of router_interval_s after a cycle starts during which it may start variable writes.
WRITE_DEADLINE_FRACTION = 0.5
DEFERRED = "cycle write deadline passed, deferred to the next cycle"
# Hosted recovery runs first in each cycle. It may use at most this share of the write window from its start, and
# never the final ROUTING_RESERVE share, which stays for ordinary routing. Every recovery step is bounded by it.
RECOVERY_SHARE = 0.4
ROUTING_RESERVE = 0.2
# How long a fence from an exited controller keeps its repository blocked. A recovery PATCH sent before a crash can
# still reach GitHub after the process is gone; the request timeout is far shorter than this.
FENCE_GRACE_SECONDS = 600
VARIABLE = "CI_RUNNER"
MANUAL_RESTORE = ('verify the exact repository in GitHub, set its existing CI_RUNNER value to the JSON string '
                  '"ubuntu-latest" (including its quote characters), then use Confirm hosted '
                  '(POST /api/v1/repo-confirm-hosted), which reads GitHub to verify the value and clears the '
                  'recovery without re-admitting the repository')

NO_BASELINE = ("blocked: CIPool has no ownership baseline (GitHub's updated_at read right after its confirmed write), "
               "so it cannot tell whether an operator edited CI_RUNNER since; it will not write automatically; ")
EDITED_SINCE = ("blocked: CI_RUNNER was changed in GitHub after CIPool's confirmed write (its updated_at differs from "
                "the baseline CIPool recorded), even though the text matches; CIPool will not overwrite it; ")
FENCED = ("A hosted restore request to GitHub may still be in flight for this repository. Retry after the next "
          "routing cycle has confirmed its outcome.")

# Unsettled recovery writes (F-D). A fence row is written before a recovery PATCH may leave and removed when that
# request finishes. A fence belongs to one process; only that process can tell whether its request is still running.
_BOOT = uuid.uuid4().hex
_INFLIGHT = set()
# Attempts whose outcome is unknown in this process (no HTTP answer): their fence stays until the grace period ends.
_UNSETTLED = set()
_INFLIGHT_LOCK = threading.Lock()


def _process_token():
    return f"{os.getpid()}:{_BOOT}"


def _fence_in_flight(fence):
    """Whether the request behind a fence row may still be running."""
    process = str(fence["process"])
    if process == _process_token():
        with _INFLIGHT_LOCK:
            return fence["attempt"] in _INFLIGHT or fence["attempt"] in _UNSETTLED
    pid = process.split(":", 1)[0]
    try:
        pid = int(pid)
    except ValueError:
        return True
    if pid == os.getpid():
        return False  # An earlier process with this PID (a restarted container) has stopped.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def record_manual_recovery(c, repo, owner, github_id, now, detail):
    """Record an identity-bound recovery that only an operator can complete (Confirm hosted).

    It lives outside managed_variables, so it is never ownership evidence and never reaches automatic recovery."""
    c.execute("""INSERT INTO manual_recoveries(repo,owner,github_id,requested_at,reason) VALUES(?,?,?,?,?)
                 ON CONFLICT(repo) DO UPDATE SET owner=excluded.owner,github_id=excluded.github_id,
                 requested_at=excluded.requested_at,reason=excluded.reason""", (repo, owner, github_id, now, detail))


# A routing write is recorded here before it is sent. A confirmed write moves to managed_variables in the same
# transaction that removes the intent. An intent left over from a stopped controller, or a send whose outcome is
# unknown, becomes 'ambiguous': it is never ownership evidence, so it never enables automatic recovery.
def _atomic(db, work):
    """Run work(connection) in one immediate transaction, so other processes cannot interleave."""
    with db._lock:
        c = db._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            result = work(c)
            c.commit()
            return result
        except BaseException:
            c.rollback()
            raise
        finally:
            if db._mem is None:
                c.close()


class _AppOnlyTokens:
    """Installation credentials from the approved GitHub App only. Never a PAT or a gh login."""

    def __init__(self, tokens):
        self.app = getattr(tokens, "app", None)

    def resolve(self, owner, purpose="repo"):
        if purpose == "repo" and self.app is not None and self.app.configured():
            token = self.app.installation_token(owner)
            if token:
                return "app", token
        return "app-unavailable", None

    def token(self, owner, purpose="repo"):
        return self.resolve(owner, purpose)[1]

    def kind(self, owner, purpose="repo"):
        return self.resolve(owner, purpose)[0]


class _BudgetExhausted(Exception):
    """The recovery budget ended before a request finished. `sent` is True when a write may have gone out."""

    def __init__(self, sent=False):
        super().__init__("recovery budget exhausted")
        self.sent = sent


class _SendGate:
    """Decides, under one lock, whether an abandoned request may still send or whether it already did."""

    def __init__(self):
        self._lock = threading.Lock()
        self._closed = self._opened = False

    def open(self):
        with self._lock:
            if self._closed:
                return False
            self._opened = True
            return True

    def close(self):
        with self._lock:
            self._closed = True
            return self._opened


def fleet_value(labels=None):
    return json.dumps(labels or FLEET_DEFAULT)


def validate_routing_setting(key, value):
    """Return the stored form of a routing setting, or raise ValueError (CLI, API, config and database share it)."""
    if key not in ROUTING_DEFAULTS:
        raise ValueError(f"unknown routing setting {key!r}; known: {', '.join(ROUTING_DEFAULTS)}")
    if value not in POOL_WITHOUT_WORKER_MODES:
        raise ValueError(f"{key} must be one of {', '.join(POOL_WITHOUT_WORKER_MODES)}")
    return value


def validate_routing_config(cfg):
    """Reject a `[routing]` section with unknown keys or invalid values (stops the controller at startup)."""
    section = cfg.get("routing", {})
    if not isinstance(section, dict):
        raise ValueError("[routing] must be a table")
    for key, value in section.items():
        try:
            validate_routing_setting(key, value)
        except ValueError as error:
            raise ValueError(f"routing.{key}: {error}") from None


def routing_settings(cfg, db):
    """{key: (value, source)}: saved setting > `[routing]` in config.toml > default. Invalid saved text falls through."""
    out = {}
    section = cfg.get("routing") or {}
    for key, default in ROUTING_DEFAULTS.items():
        saved = db.get(key)
        try:
            if saved is not None:
                out[key] = (validate_routing_setting(key, saved), "settings")
                continue
        except ValueError:
            pass
        out[key] = (validate_routing_setting(key, section[key]), "config") if key in section else (default, "default")
    return out


def sku_multiplier(sku):
    s = (sku or "").lower()
    if "macos" in s or "mac" in s.split():
        return 10
    if "windows" in s:
        return 2
    return 1


def hosted_minutes(usage, private_repos, count_self_hosted=False, use_multipliers=True, *, period=None):
    """Sum hosted Actions minutes for private repos.

    VERIFY (spec F1/F5): field names come from GitHub's usage endpoint
    (usageItems[].product/sku/unitType/quantity/repositoryName). If `quantity` is already
    multiplied by GitHub, set use_multipliers=False in config.
    """
    if not isinstance(usage, dict) or not isinstance(usage.get("usageItems"), list):
        raise ValueError("invalid billing response")
    total = 0.0
    for it in usage["usageItems"]:
        if not isinstance(it, dict) or not isinstance(it.get("product"), str):
            raise ValueError("invalid billing item")
        if it["product"].lower() != "actions":
            continue
        if period is not None and "date" in it:
            # GitHub sends a UTC timestamp ("2026-11-01T00:00:00Z"); accept a bare date too.
            date = datetime.datetime.fromisoformat(str(it["date"]).replace("Z", "+00:00")).date()
            if (date.year, date.month) != (period.year, period.month):
                raise ValueError("unexpected billing item date")
        if str(it.get("unitType", "minutes")).lower() not in ("minutes", "minute"):
            continue
        sku = it.get("sku", "")
        if "self" in sku.lower() and not count_self_hosted:
            continue
        repo = it.get("repositoryName")
        if isinstance(repo, str) and private_repos is not None and private_repos.get(repo.casefold()) is False:
            continue  # known public repository
        q = float(it["quantity"])
        if isinstance(it["quantity"], bool) or not math.isfinite(q) or q < 0:
            raise ValueError("invalid billing quantity")
        total += q * (sku_multiplier(sku) if use_multipliers else 1)
    if not math.isfinite(total):
        raise ValueError("invalid billing total")
    return total


def decide(allowance, used, reserve, current, hysteresis, pool_online, usage_known=True, last=None,
           without_worker="always", pool_enabled=True):
    """Pure decision. Returns (target, reason). target is 'hosted' or 'fleet'.

    without_worker is the pool_without_worker mode; pool_enabled says whether an enabled worker with slots could
    serve the repository even though none is online now.
    """
    if not usage_known:
        return (last or "hosted"), "usage unknown: holding existing routing"
    remaining = allowance - used
    threshold = reserve + (hysteresis if current == "fleet" else 0)
    target = "hosted" if remaining > threshold else "fleet"
    reason = f"remaining {remaining:.0f} {'>' if target == 'hosted' else '<='} threshold {threshold:.0f}"
    if target == "fleet" and not pool_online:
        if remaining > 0:
            return "hosted", reason + "; no pool machine online, allowance left -> hosted"
        if without_worker == "always":
            return "fleet", reason + "; no pool machine online and allowance exhausted -> fleet (queued beats blocked)"
        if without_worker == "if-enabled" and pool_enabled:
            return "fleet", (reason + "; no pool machine online, allowance exhausted, an enabled worker can serve it "
                             "-> fleet (queued until it is back)")
        if without_worker == "if-enabled":
            return "hosted", (reason + "; allowance exhausted and no enabled worker can serve this repository -> "
                              "hosted (pool_without_worker=if-enabled)")
        return "hosted", reason + "; allowance exhausted and no pool machine online -> hosted (pool_without_worker=never)"
    return target, reason


@dataclass(frozen=True)
class QuotaUsage:
    visible: float
    known: float
    after_cutoff: float

    def estimate(self, coverage, margin):
        projected = usage_ledger.effective_used(self.visible, coverage, margin)
        return max(self.known, projected + self.after_cutoff)


@dataclass(frozen=True)
class BillingSample:
    used: float
    observed_at: int
    scope: tuple = ()  # repository names and GitHub IDs when billing was read


@dataclass(frozen=True)
class RoutingObservation:
    observed_at: int
    usage_mode: str
    scan: usage_ledger.CompletedScan | None = None
    known_used: float | None = None  # set only when observed usage alone selected the pool
    reserve: float = 0
    calibrated: bool = False
    policy: tuple | None = None


class Router:
    def __init__(self, db, gh, cfg, notify=None, now=None, in_inventory=None):
        self.db, self.gh, self.cfg, self.notify = db, gh, cfg, notify
        # Whether a worker row is still in the deployment inventory (ssh_hosts, kubernetes_workers); dispatch never
        # places on one that is not, so it cannot count as an enabled worker either.
        self.in_inventory = in_inventory or (lambda machine: True)
        self._deferred_notifications = []
        self.now = now or time.time
        self.ledger = usage_ledger.Ledger(db, gh, cfg, self.now)
        self._turn = 0  # Which account goes first; only a full, unfiltered cycle advances it.
        self._billing_samples = {}
        self._covered_billing_samples = {}
        self._write_deadline = 0.0  # Set by each cycle; outside a cycle every write is refused.
        # (login, repo) -> sequence number of the first deferral the deadline caused. The next cycle routes these
        # accounts first, including estimate-mode and fallback accounts, and their deferred repositories first within
        # each account, earliest deferral first so a fixed write budget cannot starve the last one.
        self._deferred = {}
        self._deferral_seq = itertools.count()
        self._completed_scans = {}  # login -> latest CompletedScan whose estimate had no unknown minutes
        self._slow_sync = set()  # logins whose last ledger sync took longer than the whole write window
        self._write_window = 0.0

    def _start_cycle(self):
        """No write may start after half the router interval, so the last one lands well within the next interval."""
        try:
            interval = max(0.0, float(self.cfg.get("router_interval_s", 600)))
        except (TypeError, ValueError, OverflowError):
            interval = 600.0
        self._write_window = interval * WRITE_DEADLINE_FRACTION
        self._write_deadline = self.now() + self._write_window
        telemetry.ROUTER_WRITE_WINDOW.set(self._write_window)

    def _deadline_passed(self):
        return self.now() >= self._write_deadline

    def _sync_ledger(self, login, budget):
        """Return estimated quota use and repository scope after a complete scan."""
        if budget is None:
            self.db.x("UPDATE owners SET ledger_synced_at=NULL WHERE login=?", (login,))
            return None, None
        try:
            scan = self.ledger.sync(login, budget)
            summary = self.ledger.summary(login)
            estimate = None
            if scan:
                visible = self.ledger.summary(login, through=scan.cutoff, repos=scan.repos)
                if summary["unknown_minutes"] or visible["unknown_minutes"]:
                    scan = None
                else:
                    known = summary["quota_minutes"]
                    through_cutoff = self.ledger.summary(login, through=scan.cutoff)["quota_minutes"]
                    estimate = QuotaUsage(visible["quota_minutes"], known, max(0.0, known - through_cutoff))
        except (GHError, KeyError, TypeError, ValueError, OverflowError):
            self.db.x("UPDATE owners SET ledger_synced_at=NULL WHERE login=?", (login,))
            return None, None  # Exact readings are independent of the ledger.
        self.db.x("UPDATE owners SET hosted_usd=?, pool_minutes=?, pool_saved_usd=?, ledger_synced_at=? WHERE login=?",
                  (summary["hosted_usd"], summary["pool_minutes"], summary["pool_saved_usd"],
                   scan.cutoff if scan else None, login))
        return estimate, scan

    def _usage_alert(self, login, error, apply):
        if error is None:
            self.db.x("UPDATE owners SET fail_count=0 WHERE login=?", (login,))
            self.db.resolve_alert("usage-unreadable", login)
            return
        self.db.x("UPDATE owners SET fail_count=fail_count+1 WHERE login=?", (login,))
        fails = self.db.one("SELECT fail_count FROM owners WHERE login=?", (login,))["fail_count"]
        if fails >= int(self.cfg.get("alert_after_failures", 3)):
            detail = f"{login}: {error}"
            self.db.x("""UPDATE alerts SET detail=? WHERE kind='usage-unreadable' AND key=?
                         AND resolved_at IS NULL AND detail<>?""", (detail, login, detail))
            self.db.raise_alert("usage-unreadable", login, detail, self.notify if apply else None)

    def pool_online(self, repo=None):
        """Whether at least one healthy worker can serve this repo (or the pool when omitted).

        Do not require a free slot: saturation is temporary queue pressure, not loss of routing eligibility.
        Dispatch applies the allow-list and free-slot checks when placing each job.
        """
        machines = self.db.q("""SELECT * FROM machines WHERE enabled=1 AND slots>0 AND online=1
                             AND backoff_until<=? AND probe_checked_at>=?""",
                             (self.now(), self.now() - max(30, self.cfg.get("loop_interval_s", 15) * 3)))
        labels = {str(label).lower() for label in self.cfg.get("fleet_labels", FLEET_DEFAULT)}
        machines = [m for m in machines if self.in_inventory(m) and supports_runner(m, self.cfg.get("runner", {}))
                    and labels <= set(machine_labels(m))
                    and (repo is None or machine_allows(m, repo))]
        if self.db.is_live():
            from . import live  # dispatch places nothing on a worker held out of this live session; neither do we
            machines = [m for m in machines if live.placeable(self.db, m["name"])]
        if self.cfg.get("placement", {}).get("enabled"):
            # Only workers whose headroom can be sampled need a fresh sample. Kubernetes workers never get one
            # (the cluster scheduler places pods), and placement relies on their slots, as dispatch does.
            minimum = self.now() - max(30, self.cfg.get("loop_interval_s", 15) * 3)
            machines = [m for m in machines if not measures_headroom(m) or (
                m["capacity_checked_at"] is not None and m["capacity_checked_at"] >= minimum)]
        return bool(machines)

    def pool_enabled(self, repo):
        """Whether an enabled worker with slots could serve this repo, whatever its health right now."""
        labels = {str(label).lower() for label in self.cfg.get("fleet_labels", FLEET_DEFAULT)}
        return any(supports_runner(m, self.cfg.get("runner", {})) and labels <= set(machine_labels(m))
                   and machine_allows(m, repo) and self.in_inventory(m)
                   for m in self.db.q("SELECT * FROM machines WHERE enabled=1 AND slots>0"))

    def without_worker(self):
        return routing_settings(self.cfg, self.db)[POOL_WITHOUT_WORKER][0]

    def run(self, apply=False, owner_filter=None, repo_filter=None, can_apply=None, *, begin_preview=None,
            rotate=True):
        """rotate=False (routing previews) leaves the account rotation of scheduled cycles unchanged."""
        try:
            return self._run_with_preview(apply=apply, owner_filter=owner_filter, repo_filter=repo_filter,
                                          can_apply=can_apply, begin_preview=begin_preview, rotate=rotate)
        finally:
            # Recovery notifications wait until the routing write window has closed, so a slow notifier cannot use it.
            self._send_deferred_notifications()

    def _defer_notify(self, kind, key, detail):
        self._deferred_notifications.append((kind, key, detail))

    def _send_deferred_notifications(self):
        pending, self._deferred_notifications = self._deferred_notifications, []
        for kind, key, detail in pending:
            if self.notify is None:
                continue
            try:
                self.notify(kind, key, detail)
            except Exception:
                pass  # A failed notification keeps its alert open; the alert itself was already recorded.

    def _run_with_preview(self, apply=False, owner_filter=None, repo_filter=None, can_apply=None, *, begin_preview=None,
                          rotate=True):
        with self.db.operation("router"):
            if begin_preview is not None and not begin_preview():
                return []
            return self._run(apply, owner_filter, repo_filter, can_apply, rotate and begin_preview is None)

    def _run(self, apply, owner_filter, repo_filter, can_apply, rotate=True):
        self._start_cycle()
        self._reconcile_write_intents()
        self._recover_hosted(apply, owner_filter, repo_filter, can_apply)
        accounts = []
        if repo_filter:
            target_repo = self.db.one("SELECT owner FROM repos WHERE full_name=?", (repo_filter,))
            if not target_repo or (owner_filter and owner_filter != target_repo["owner"]):
                return []
            owner_filter = target_repo["owner"]

        for o in self.db.q("SELECT * FROM owners ORDER BY login"):
            if owner_filter and o["login"] != owner_filter:
                continue
            enabled = self._enabled_repos(o)
            repos = [r for r in enabled if r["workflow_verified"]]
            selected = [r for r in repos if not repo_filter or r["full_name"] == repo_filter]
            read_billing = any(not repo_filter or r["full_name"] == repo_filter for r in enabled)
            reserve = max(o["reserve_minutes"], sum(r["concurrent_jobs"] * r["expected_job_minutes"] for r in repos))
            accounts.append((o, selected, reserve, self._policy(o, repos), read_billing))

        if not accounts:
            if not owner_filter and not repo_filter:
                self._forget_slow_sync(set())
                telemetry.SLOW_SYNC_ACCOUNTS.set(0)
            return []

        # Rotate the first account so earlier accounts cannot use up every cycle's write window or shared
        # ledger budget. Routing and ledger sync share one turn: both see the same accounts in the same cycle.
        first = self._turn % len(accounts)
        if rotate and not owner_filter and not repo_filter:
            self._turn = first + 1
        in_turn = accounts[first:] + accounts[:first]
        if not owner_filter and not repo_filter:
            # Forget deferrals for repositories that are no longer routed.
            routed = {(o["login"], r["full_name"]) for o, selected, *_ in accounts for r in selected}
            self._deferred = {key: seq for key, seq in self._deferred.items() if key in routed}
        # Accounts with writes the deadline deferred go first, earliest deferral first; the stable sort keeps the
        # rotation among the rest.
        deferred_owners = {}
        for (login, _), seq in self._deferred.items():
            deferred_owners[login] = min(seq, deferred_owners.get(login, seq))
        in_turn.sort(key=lambda account: (account[0]["login"] not in deferred_owners,
                                          deferred_owners.get(account[0]["login"], 0)))

        try:
            budget = (usage_ledger.RequestBudget(self.cfg) if usage_ledger.settings(self.cfg)["enabled"] else None)
        except (ValueError, TypeError, OverflowError):
            budget = None
        decisions = {}
        billing_errors = {}
        synced = set()
        for o, selected, reserve, policy, read_billing in in_turn:
            login = o["login"]
            if not read_billing or o["usage_mode"] == "estimate":
                if o.get("billing_note"):
                    self.db.x("UPDATE owners SET billing_note='' WHERE login=?", (login,))
            else:
                observed_at = int(self.now())
                period = datetime.datetime.fromtimestamp(observed_at, datetime.timezone.utc)
                scope = self.ledger.scope(login)
                used, error = self._billing(login, period, o.get("account_type") == "organization")
                self.db.x("UPDATE owners SET billing_note=? WHERE login=?", (error or "", login))
                if error is None:
                    self._usage_alert(login, None, apply)
                    # Discovery may change the scope during the read; such a reading still routes but cannot calibrate.
                    if self.ledger.scope(login) == scope:
                        self._billing_samples[login] = BillingSample(used, observed_at, scope)
                    decisions[login] = self._route(
                        o, selected, apply, reserve, can_apply, used, "exact",
                        observation=RoutingObservation(observed_at, o["usage_mode"] or "auto", policy=policy))
                    continue
                billing_errors[login] = error
                if not selected:
                    self._usage_alert(login, error, apply)
            if login in deferred_owners:
                # Estimate-mode or fallback routing that the deadline deferred runs now, before later accounts'
                # exact routing can use up the write window again. A sync longer than the window waits for the
                # second pass, after exact routing, so it cannot defer other accounts' writes every cycle; the
                # short write from its last completed scan still runs now.
                self._route_previous_scan(o, selected, reserve, policy, apply, can_apply, decisions, billing_errors)
                if login not in self._slow_sync:
                    self._ledger_route(o, selected, reserve, policy, budget, apply, can_apply, decisions,
                                       billing_errors)
                    synced.add(login)

        for o, selected, reserve, policy, _ in in_turn:
            if o["login"] not in synced:
                self._ledger_route(o, selected, reserve, policy, budget, apply, can_apply, decisions, billing_errors)
        if not owner_filter and not repo_filter:
            self._forget_slow_sync({o["login"] for o, *_ in accounts})
        telemetry.SLOW_SYNC_ACCOUNTS.set(len(self._slow_sync))
        telemetry.DEFERRED_WRITES.set(len(self._deferred))
        return [row for o, *_ in accounts for row in decisions.get(o["login"], [])]

    # --- routing write intents ----------------------------------------------------------------------------------
    def _reconcile_write_intents(self):
        """Runs under the router lock, so no routing write is in flight: a 'sending' intent outlived its controller."""
        for intent in self.db.q("SELECT repo FROM routing_write_intents WHERE state='sending'"):
            self._ambiguous_write(intent["repo"], "the controller stopped before it recorded the outcome")

    def _ambiguous_write(self, repo, why):
        def mark(c):
            row = c.execute("SELECT owner,github_id,restore_requested FROM routing_write_intents WHERE repo=?",
                            (repo,)).fetchone()
            c.execute("UPDATE routing_write_intents SET state='ambiguous',prior=NULL WHERE repo=?", (repo,))
            pending = c.execute("SELECT 1 FROM managed_variables WHERE repo=? AND recovery_pending=1",
                                (repo,)).fetchone()
            if row is not None and row["restore_requested"] and not pending:
                record_manual_recovery(c, repo, row["owner"], row["github_id"], self.now(),
                                       "manual: a CIPool CI_RUNNER write has an unknown outcome; " + MANUAL_RESTORE)
        _atomic(self.db, mark)
        self.db.raise_alert(
            "routing-write-ambiguous", repo,
            f"{repo}: a CIPool CI_RUNNER write may have reached GitHub, but {why}. CIPool does not treat the current "
            f"value as its own, so disable-and-restore cannot recover it automatically; {MANUAL_RESTORE}",
            self._defer_notify)

    def _begin_write_intent(self, login, repo, github_id, value):
        """Record the intent. An earlier ambiguous record is kept in `prior` so a failed attempt cannot erase it."""
        def begin(c):
            old = c.execute("SELECT * FROM routing_write_intents WHERE repo=?", (repo,)).fetchone()
            prior = None
            if old is not None:
                prior = (json.dumps({key: old[key] for key in ("owner", "github_id", "value", "started_at")})
                         if old["state"] == "ambiguous" else old["prior"])
            c.execute("""INSERT INTO routing_write_intents(repo,owner,github_id,value,started_at,state,
                                                           restore_requested,prior)
                         VALUES(?,?,?,?,?,'sending',0,?) ON CONFLICT(repo) DO UPDATE SET owner=excluded.owner,
                         github_id=excluded.github_id,value=excluded.value,started_at=excluded.started_at,
                         state='sending',restore_requested=0,prior=excluded.prior""",
                      (repo, login, github_id, value, self.now(), prior))
        _atomic(self.db, begin)

    def _drop_write_intent(self, repo):
        """Nothing reached GitHub. An earlier ambiguous record stays ambiguous; a restore requested meanwhile has no
        CIPool write to restore, so it becomes a manual recovery that Confirm hosted can clear."""
        def drop(c):
            row = c.execute("""SELECT owner,github_id,restore_requested,prior FROM routing_write_intents
                               WHERE repo=? AND state='sending'""", (repo,)).fetchone()
            if row is None:
                return False
            if row["prior"]:
                prior = json.loads(row["prior"])
                c.execute("""UPDATE routing_write_intents SET owner=?,github_id=?,value=?,started_at=?,
                             state='ambiguous',restore_requested=0,prior=NULL WHERE repo=?""",
                          (prior["owner"], prior["github_id"], prior["value"], prior["started_at"], repo))
            else:
                c.execute("DELETE FROM routing_write_intents WHERE repo=? AND state='sending'", (repo,))
            pending = c.execute("SELECT 1 FROM managed_variables WHERE repo=? AND recovery_pending=1",
                                (repo,)).fetchone()
            if row["restore_requested"] and not pending:
                record_manual_recovery(c, repo, row["owner"], row["github_id"], self.now(),
                                       "manual: CIPool has no recorded write to restore; " + MANUAL_RESTORE)
                return True
            return False
        if _atomic(self.db, drop):
            self.db.raise_alert("hosted-recovery", repo,
                                f"{repo}: disabled while a routing write was pending; the write was not sent, so "
                                f"CIPool has no recorded write to restore. {MANUAL_RESTORE}", self._defer_notify)

    def _confirm_write(self, login, repo, github_id, value):
        """Record a confirmed write and remove its intent together, honoring a restore requested while it was sent."""
        def confirm(c):
            intent = c.execute("SELECT restore_requested FROM routing_write_intents WHERE repo=?", (repo,)).fetchone()
            requested = int(bool(intent and intent["restore_requested"]))
            c.execute("""INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending,
                                                       recovery_status,baseline_updated_at)
                         VALUES(?,?,?,?,?,?,?,NULL) ON CONFLICT(repo) DO UPDATE SET owner=excluded.owner,
                         github_id=excluded.github_id,value=excluded.value,updated_at=excluded.updated_at,
                         baseline_updated_at=NULL,
                         recovery_pending=CASE WHEN managed_variables.github_id IS excluded.github_id
                             THEN MAX(managed_variables.recovery_pending,excluded.recovery_pending)
                             ELSE excluded.recovery_pending END,
                         recovery_status=CASE WHEN excluded.recovery_pending=1 THEN 'pending'
                                              ELSE managed_variables.recovery_status END""",
                      (repo, login, github_id, value, self.now(), requested, "pending" if requested else ""))
            c.execute("DELETE FROM routing_write_intents WHERE repo=?", (repo,))
        _atomic(self.db, confirm)
        self.db.resolve_alert("routing-write-ambiguous", repo)
        # No ownership baseline is recorded. GitHub's write response has no revision and a read-back cannot prove that
        # the revision is ours, so automatic recovery is off: a recovery waits for the owner's manual confirmation.

    # --- hosted recovery ---------------------------------------------------------------------------------------
    def _app_client(self):
        """A view of the GitHub client that can only authenticate as the approved App. It shares rate-limit state."""
        client = copy.copy(self.gh)
        client.tokens = _AppOnlyTokens(self.gh.tokens)
        return client

    def _bounded(self, deadline, fn, *args, gate=None, **kwargs):
        """Run fn within the recovery budget. Wall-clock bounded, including App token minting and DNS.

        A request still running at the deadline is abandoned: a read's late result is discarded, and a write whose
        `gate` was not yet opened can no longer send. A write that may have been sent is reported as such.
        """
        remaining = deadline - self.now()
        if remaining <= 0:
            raise _BudgetExhausted()
        result, done = {}, threading.Event()

        def call():
            try:
                result["value"] = fn(*args, **kwargs)
            except BaseException as error:  # handed back to the waiting thread
                result["error"] = error
            finally:
                done.set()

        threading.Thread(target=call, name="cipool-hosted-recovery", daemon=True).start()
        if not done.wait(remaining):
            raise _BudgetExhausted(sent=gate.close() if gate is not None else False)
        if "error" in result:
            raise result["error"]
        return result["value"]

    @staticmethod
    def _same_repository(client, item):
        """The repository GitHub serves at this name is the recorded private, unarchived repository ID."""
        _, data = client.request(item["owner"], "GET", f"/repos/{item['repo']}")
        return (isinstance(data, dict) and data.get("id") == item["github_id"] and data.get("private") is True
                and data.get("archived") is False
                and str(data.get("full_name", "")).casefold() == item["repo"].casefold())

    @staticmethod
    def _read_variable(client, owner, repo):
        """Return {"value", "updated_at"}, or None when the variable does not exist."""
        try:
            status, data = client.request(owner, "GET", f"/repos/{repo}/actions/variables/{VARIABLE}")
        except GHError as error:
            if error.status == 404:
                return None
            raise
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("value"), str):
            raise GHError(status or 0, "unexpected variable response")
        return {"value": data["value"], "updated_at": data.get("updated_at")}

    def _complete_recovery(self, repo, value, owner, github_id):
        """Finish a recovery for the repository identity that was verified. A replacement under the same name keeps
        its cached value and its alert: the recovery record and the repository update both match the identity."""
        def finish(c):
            if not c.execute("UPDATE repos SET ci_runner=? WHERE full_name=? AND owner=? AND github_id IS ?",
                             (value, repo, owner, github_id)).rowcount:
                return False
            c.execute("DELETE FROM managed_variables WHERE repo=? AND owner=? AND github_id IS ?",
                      (repo, owner, github_id))
            return True
        if _atomic(self.db, finish):
            self.db.resolve_alert("hosted-recovery", repo)

    def _open_fence(self, repo, attempt):
        """Record the fence before a request can leave. Returns False, and opens nothing, when another request's fence
        still holds the repository: an overwrite would hide a request that may still land."""
        with _INFLIGHT_LOCK:
            _INFLIGHT.add(attempt)
        inserted = self.db.x("""INSERT INTO recovery_write_fences(repo,process,attempt,opened_at) VALUES(?,?,?,?)
                                ON CONFLICT(repo) DO NOTHING""",
                             (repo, _process_token(), attempt, self.now()))
        if not inserted:
            with _INFLIGHT_LOCK:
                _INFLIGHT.discard(attempt)
            return False
        return True

    def _close_fence(self, repo, attempt):
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(attempt)
            _UNSETTLED.discard(attempt)
        try:
            self.db.x("DELETE FROM recovery_write_fences WHERE repo=? AND attempt=?", (repo, attempt))
        except Exception:  # A late request may finish after shutdown closed the database.
            pass

    def _reconcile_fences(self):
        """Clear fences whose request has finished; return the repositories with a request possibly in flight.

        Runs under the router lock. The caller then reads CI_RUNNER before any further action on the repository."""
        unsettled = set()
        for fence in self.db.q("SELECT * FROM recovery_write_fences"):
            # A request sent by a process that has since exited may still reach GitHub for a while, so its fence
            # holds for the grace period after it opened. The same process's own finished requests clear at once.
            # A fence older than the grace period is stale whatever its PID says: a request runs for less than the
            # grace, and a reused PID must not keep a repository blocked forever.
            young = self.now() - fence["opened_at"] < FENCE_GRACE_SECONDS
            if young and (fence["process"] != _process_token() or _fence_in_flight(fence)):
                unsettled.add(fence["repo"])
            else:
                with _INFLIGHT_LOCK:
                    _UNSETTLED.discard(fence["attempt"])
                self.db.x("DELETE FROM recovery_write_fences WHERE repo=? AND attempt=?",
                          (fence["repo"], fence["attempt"]))
        return unsettled

    def _recover_hosted(self, apply, owner_filter, repo_filter, can_apply):
        """Retry only explicit, durable recovery intents backed by a successful CIPool write.

        Recovery shares the cycle's write window and runs first. Every GitHub request it makes, including App token
        minting, is bounded by the recovery deadline: at most RECOVERY_SHARE of the window from its start and never
        into the final ROUTING_RESERVE share. Ordinary routing therefore keeps at least 1 - RECOVERY_SHARE of the
        window. Recovery reads and writes use only the approved App credential.
        """
        recovery_deadline = min(self._write_deadline - self._write_window * ROUTING_RESERVE,
                                self.now() + self._write_window * RECOVERY_SHARE)

        def may_recover():
            return (apply and self.db.is_live() and self.now() < recovery_deadline
                    and not self._deadline_passed() and (can_apply is None or can_apply()))

        recovery_sql = """SELECT m.*,r.private,r.archived,r.accessible,r.github_id AS current_id,
                                 r.owner AS current_owner,r.full_name AS current_name
                          FROM managed_variables m LEFT JOIN repos r ON r.full_name=m.repo
                          WHERE m.recovery_pending=1"""
        identity_fields = ("owner", "github_id", "value", "current_id", "current_owner", "current_name",
                           "private", "archived", "accessible")
        identity_blocked = "blocked: repository identity, visibility, archive state, or access changed; " + MANUAL_RESTORE
        changed_blocked = "blocked: CI_RUNNER changed after CIPool wrote it; CIPool will not overwrite it; " + MANUAL_RESTORE
        missing_blocked = ("blocked: CI_RUNNER no longer exists in GitHub (HTTP 404); CIPool never creates it during "
                           "recovery; " + MANUAL_RESTORE)

        def unchanged(item):
            # Discovery or a dashboard change may land while GitHub reads are outstanding. Re-read the
            # intent and the repository row so the name-addressed write cannot reach a replacement.
            row = self.db.one(recovery_sql + " AND m.repo=?", (item["repo"],))
            return row is not None and all(row[field] == item[field] for field in identity_fields)

        client = self._app_client()
        unsettled = self._reconcile_fences()
        cursor = self.db.get("hosted_recovery_cursor", "")
        pending = self.db.q(recovery_sql + " ORDER BY CASE WHEN m.repo > ? THEN 0 ELSE 1 END, m.repo", (cursor,))
        for item in pending:
            if owner_filter and item["owner"] != owner_filter or repo_filter and item["repo"] != repo_filter:
                continue
            if not may_recover():
                break
            # Persist progress before network work. A slow or conflicting entry then cannot
            # keep later repositories behind it on every cycle; the ordering wraps at the end.
            self.db.put("hosted_recovery_cursor", item["repo"])
            owner, repo = item["owner"], item["repo"]
            if repo in unsettled:
                self._recovery_status(repo, "blocked: an earlier hosted restore request may still be in flight; the "
                                            "next cycle re-reads CI_RUNNER once it has finished")
                continue
            if (item["github_id"] is None or item["current_id"] != item["github_id"] or item["current_owner"] != owner
                    or item["current_name"] != repo or item["private"] != 1
                    or item["archived"] != 0 or item["accessible"] != 1):
                self._recovery_status(repo, identity_blocked)
                continue
            try:
                if self._bounded(recovery_deadline, client.tokens.kind, owner) != "app":
                    self._recovery_status(repo, "blocked: approved GitHub App credential unavailable; recovery "
                                                "never uses a personal token; " + MANUAL_RESTORE)
                    continue
                if not may_recover():
                    break
                if not self._bounded(recovery_deadline, self._same_repository, client, item):
                    self._recovery_status(repo, identity_blocked)
                    continue
                if not may_recover():
                    break
                observed = self._bounded(recovery_deadline, self._read_variable, client, owner, repo)
                if observed is not None and observed["value"] == HOSTED:
                    # The variable read is not the identity proof: confirm the name still belongs to the reviewed
                    # repository before accepting the hosted value as this recovery's result.
                    if not self._bounded(recovery_deadline, self._same_repository, client, item):
                        self._recovery_status(repo, identity_blocked)
                        continue
                    self._complete_recovery(repo, HOSTED, item["owner"], item["github_id"])
                    continue
                if observed is None:
                    self._recovery_status(repo, missing_blocked)
                    continue
                if observed["value"] != item["value"]:
                    self._recovery_status(repo, changed_blocked)
                    continue
                if item["baseline_updated_at"] is None:
                    self._recovery_status(repo, NO_BASELINE + MANUAL_RESTORE)
                    continue
                if observed["updated_at"] != item["baseline_updated_at"]:
                    self._recovery_status(repo, EDITED_SINCE + MANUAL_RESTORE)
                    continue
                if not may_recover():
                    break

                # GitHub's Variables API has no conditional update and no repository-ID-addressed endpoint. Just
                # before the PATCH leaves, re-read the repository ID and the variable (value and updated_at) and
                # refuse on any difference, then recheck admission last so an abandoned request cannot send late.
                gate, conflict, attempt = _SendGate(), [], uuid.uuid4().hex

                def guard(item=item, observed=observed, gate=gate, conflict=conflict, attempt=attempt):
                    if not self._same_repository(client, item):
                        conflict.append(identity_blocked)
                        return False
                    fresh = self._read_variable(client, item["owner"], item["repo"])
                    if fresh != observed:
                        conflict.append("hosted" if fresh is not None and fresh["value"] == HOSTED
                                        else missing_blocked if fresh is None else changed_blocked)
                        return False
                    if not may_recover():
                        return False
                    if not unchanged(item):
                        conflict.append(identity_blocked)
                        return False
                    # The fence is durable before the request can leave; it outlives an abandoned request.
                    if not self._open_fence(item["repo"], attempt):
                        conflict.append(FENCED)
                        return False
                    if gate.open():
                        return True
                    self._close_fence(item["repo"], attempt)
                    return False

                def send(owner=owner, repo=repo, guard=guard, attempt=attempt):
                    try:
                        result = client.request(owner, "PATCH", f"/repos/{repo}/actions/variables/{VARIABLE}",
                                                {"name": VARIABLE, "value": HOSTED}, before_send=guard)
                    except GHError as error:
                        if error.status == 0 or error.status >= 500:
                            # No answer or a server error: the PATCH may still apply. Keep the fence until the grace ends.
                            with _INFLIGHT_LOCK:
                                _UNSETTLED.add(attempt)
                        else:
                            self._close_fence(repo, attempt)
                        raise
                    except BaseException:
                        self._close_fence(repo, attempt)
                        raise
                    self._close_fence(repo, attempt)
                    return result

                try:
                    self._bounded(recovery_deadline, send, gate=gate)
                except WriteRefused:
                    if conflict == ["hosted"]:
                        self._complete_recovery(repo, HOSTED, item["owner"], item["github_id"])
                    elif conflict:
                        self._recovery_status(repo, conflict[0])
                    elif not may_recover():
                        break
                    continue
                except _BudgetExhausted as error:
                    if error.sent:
                        self._recovery_status(repo, "blocked: hosted restore was sent but its outcome is unknown; "
                                                    "re-admission and disable-and-restore are refused until the "
                                                    "request finishes; the next cycle re-reads CI_RUNNER before any "
                                                    "further write")
                    break
                except RateLimited:
                    break
                except GHError as error:
                    if error.status == 404:
                        self._recovery_status(repo, missing_blocked)
                    elif error.status == 0 or error.status >= 500:
                        self._recovery_status(repo, f"blocked: hosted restore outcome unknown (HTTP {error.status}); "
                                                    "the next cycle re-reads CI_RUNNER before any further write")
                    else:
                        raise
                    continue

                # Written. GitHub addresses the variable by name, so confirm the same repository ID still holds the
                # name after the write, then read the value back.
                try:
                    same = self._bounded(recovery_deadline, self._same_repository, client, item)
                    written = self._bounded(recovery_deadline, self._read_variable, client, owner, repo)
                except _BudgetExhausted:
                    self._recovery_status(repo, "blocked: hosted restore written; verification continues next cycle")
                    break
                if not same:
                    self._recovery_status(repo, "blocked: repository identity changed around the hosted restore "
                                                "write, so the write target is ambiguous; " + MANUAL_RESTORE)
                    continue
                if written is None or written["value"] != HOSTED:
                    self._recovery_status(repo, "blocked: hosted restore read-back did not match; " + MANUAL_RESTORE)
                    continue
                self._complete_recovery(repo, HOSTED, item["owner"], item["github_id"])
            except _BudgetExhausted:
                break
            except RateLimited:
                break
            except Exception as error:
                status = (f'blocked: GitHub recovery unavailable ({getattr(error, "status", "access error")}); '
                          + MANUAL_RESTORE)
                self._recovery_status(repo, status)

    def _recovery_status(self, repo, detail):
        self.db.x("UPDATE managed_variables SET recovery_status=? WHERE repo=?", (detail, repo))
        self.db.raise_alert("hosted-recovery", repo, detail, self._defer_notify)

    def confirm_hosted(self, repo, expected=None, check_expected=False):
        """Owner action after a manual fix: verify by reading GitHub that CI_RUNNER is hosted, then clear CIPool's
        pending recovery and unconfirmed write records. It never writes to GitHub and never re-admits the repository.
        Returns None on success or a message. Reads may use any repository credential, including a PAT.
        """
        if not isinstance(repo, str) or not repo:
            return "full_name is required"
        with self.db.operation("router", blocking=False) as acquired:
            if not acquired:
                return "A routing cycle is running. Retry when it finishes."
            if repo in self._reconcile_fences():
                return FENCED
            current = self.db.one("SELECT owner, github_id FROM repos WHERE full_name=?", (repo,))
            if current is None:
                return "The recorded repository identity no longer matches inventory; refresh inventory and review it."
            # Records belong to one repository identity. A record left by an earlier repository with this name must
            # not be selected for the current one, so every lookup is bound to the current owner and GitHub ID.
            ident = (current["owner"], current["github_id"])
            managed = self.db.one("""SELECT * FROM managed_variables WHERE repo=? AND owner=? AND github_id IS ?
                                     AND recovery_pending=1""", (repo, *ident))
            intent = self.db.one("SELECT * FROM routing_write_intents WHERE repo=? AND owner=? AND github_id IS ?",
                                 (repo, *ident))
            manual = self.db.one("SELECT * FROM manual_recoveries WHERE repo=? AND owner=? AND github_id IS ?",
                                 (repo, *ident))
            record = managed or intent or manual
            if intent is not None and self.now() - intent["started_at"] < FENCE_GRACE_SECONDS:
                # An ordinary CI_RUNNER write that was sent before a crash may still land. Clearing its intent now would
                # leave a pool value with no record, so confirmation waits out the same grace period as a fence.
                return (f"An ordinary CI_RUNNER write for this repository was sent recently and may still reach GitHub; "
                        f"retry after {FENCE_GRACE_SECONDS // 60} minutes.")
            if check_expected and current is not None and current["github_id"] != expected:
                return "This repository changed in inventory since it was shown; refresh and review the replacement first."
            if record is None:
                # A record for this name under another identity is not ours to confirm, and must be reviewed first.
                other = self.db.one("""SELECT 1 FROM managed_variables WHERE repo=? AND recovery_pending=1
                                       UNION ALL SELECT 1 FROM routing_write_intents WHERE repo=?
                                       UNION ALL SELECT 1 FROM manual_recoveries WHERE repo=?""", (repo, repo, repo))
                if other is not None:
                    return "The recorded repository identity no longer matches inventory; refresh inventory and review it."
                return "This repository has no pending hosted recovery or unconfirmed CIPool write."
            if record["github_id"] is None:
                return ("CIPool did not record this repository's GitHub ID; refresh inventory, then use "
                        "disable-and-restore again so the recovery is bound to the repository ID.")
            if current is None or current["github_id"] != record["github_id"] or current["owner"] != record["owner"]:
                return "The recorded repository identity no longer matches inventory; refresh inventory and review it."
            item = {"owner": record["owner"], "repo": repo, "github_id": record["github_id"]}
            try:
                same_before = self._identity_only(item)
                observed = self._read_variable(self.gh, item["owner"], repo)
                same_after = self._identity_only(item)
            except GHError as error:
                return f"GitHub could not be read (HTTP {error.status}); retry after checking access."
            if not (same_before and same_after):
                return "GitHub serves a different repository under this name; CIPool cannot confirm it."
            if observed is None or observed["value"] != HOSTED:
                return 'CI_RUNNER is not the JSON string "ubuntu-latest" yet; set it in GitHub, then confirm again.'

            def clear(c):
                # Discovery may have recorded a different repository under this name during the GitHub reads.
                now = c.execute("SELECT owner, github_id FROM repos WHERE full_name=?", (repo,)).fetchone()
                if now is None or now["owner"] != item["owner"] or now["github_id"] != item["github_id"]:
                    return False
                c.execute("DELETE FROM managed_variables WHERE repo=? AND github_id IS ? AND recovery_pending=1",
                          (repo, item["github_id"]))
                c.execute("DELETE FROM routing_write_intents WHERE repo=? AND github_id IS ?", (repo, item["github_id"]))
                c.execute("DELETE FROM manual_recoveries WHERE repo=? AND github_id IS ?", (repo, item["github_id"]))
                c.execute("UPDATE repos SET ci_runner=? WHERE full_name=? AND owner=? AND github_id IS ?",
                          (HOSTED, repo, item["owner"], item["github_id"]))
                return True
            if not _atomic(self.db, clear):
                return ("The repository identity in inventory changed while CIPool was confirming; refresh inventory, "
                        "review the repository, and confirm again.")
            self.db.resolve_alert("hosted-recovery", repo)
            self.db.resolve_alert("routing-write-ambiguous", repo)
            return None

    def _identity_only(self, item):
        """The repository at this name has the recorded ID; visibility is not required for a read-only check."""
        _, data = self.gh.request(item["owner"], "GET", f"/repos/{item['repo']}")
        return (isinstance(data, dict) and data.get("id") == item["github_id"]
                and str(data.get("full_name", "")).casefold() == item["repo"].casefold())

    def _forget_slow_sync(self, logins):
        """After a full cycle, drop accounts no longer routed and close slow-sync alerts that no longer apply."""
        self._slow_sync &= logins
        for alert in self.db.q("SELECT key FROM alerts WHERE kind='ledger-sync-slow' AND resolved_at IS NULL"):
            if alert["key"] not in self._slow_sync:
                self.db.resolve_alert("ledger-sync-slow", alert["key"])

    def _route_previous_scan(self, o, selected, reserve, policy, apply, can_apply, decisions, billing_errors):
        """Route a deferred account on the scan that finished too late last cycle, before collecting again."""
        login = o["login"]
        previous = self._completed_scans.get(login)
        if (selected and login not in decisions and previous is not None
                and any(owner == login for owner, _ in self._deferred)):
            # Collection can finish after the write deadline every cycle. Route on that scan when it can still
            # justify a write under the usual checks.
            estimate = self._scan_estimate(login, previous)
            if estimate is not None and self._estimate_supports_write(o, selected, reserve, estimate, previous):
                self._route_estimate(o, selected, reserve, policy, estimate, previous, apply, can_apply,
                                     decisions, billing_errors)

    def _ledger_route(self, o, selected, reserve, policy, budget, apply, can_apply, decisions, billing_errors):
        """Sync the account's ledger, then route it on the estimate if exact billing did not route it."""
        login = o["login"]
        self._route_previous_scan(o, selected, reserve, policy, apply, can_apply, decisions, billing_errors)
        started = self.now()
        # A shared budget that is already empty makes the sync return at once; that is not a fast sync.
        starved = budget is not None and budget.remaining == 0
        estimate, scan = self._sync_ledger(login, budget)
        if not starved:
            self._record_sync_time(login, self.now() - started, budget is not None, apply)
        if scan is not None and not self.ledger.is_current(login, scan):
            estimate, scan = None, None
            self.db.x("UPDATE owners SET ledger_synced_at=NULL WHERE login=?", (login,))
        if estimate is not None:
            self._completed_scans[login] = scan
        elif budget is None:
            self._completed_scans.pop(login, None)
        self._update_calibration(login, scan)
        if selected and login not in decisions:
            self._route_estimate(o, selected, reserve, policy, estimate, scan, apply, can_apply,
                                 decisions, billing_errors)
        self.db.x("UPDATE owners SET estimate_used=?, coverage=? WHERE login=?",
                  (estimate.known if estimate is not None else None, self.ledger.coverage(login), login))

    def _record_sync_time(self, login, elapsed, synced, apply):
        """Track accounts whose ledger sync outlasts the write window. Such an account cannot move back to hosted
        runners on its own scan (REFERENCE.md, slow-scan limitation), so it is measured and alerted on."""
        if elapsed <= self._write_window:
            self._slow_sync.discard(login)
            self.db.resolve_alert("ledger-sync-slow", login)
        else:
            self._slow_sync.add(login)
            self.db.raise_alert(
                "ledger-sync-slow", login,
                f"{login}: ledger sync took {elapsed:.0f}s, longer than the {self._write_window:.0f}s write window; "
                "estimate-based moves back to hosted runners wait for a sync that finishes inside the window",
                self.notify if apply else None)
            telemetry.LEDGER_SYNC_SLOW.inc()
        if synced:
            telemetry.LEDGER_SYNC_DURATION.observe(max(0.0, elapsed))

    def _scan_estimate(self, login, scan):
        """Estimated quota use through an earlier completed scan, or None when it no longer applies."""
        if not self.ledger.is_current(login, scan):
            return None
        try:
            visible = self.ledger.summary(login, through=scan.cutoff, repos=scan.repos)
            summary = self.ledger.summary(login)
            if summary["unknown_minutes"] or visible["unknown_minutes"]:
                return None
            known = summary["quota_minutes"]
            through_cutoff = self.ledger.summary(login, through=scan.cutoff)["quota_minutes"]
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        return QuotaUsage(visible["quota_minutes"], known, max(0.0, known - through_cutoff))

    def _stale(self, scan):
        return scan is not None and self.now() - scan.cutoff > self.cfg.get("router_interval_s", 600)

    def _estimate_supports_write(self, o, repos, reserve, estimate, scan):
        """Fresh totals can route either way; older totals only move to an online pool on observed usage."""
        return not self._stale(scan) or any(
            self.pool_online(repo["full_name"])
            and self._target(o, reserve, estimate.known, True, self._repo_last_target(o, repo))[0] == "fleet"
            for repo in repos)

    def _route_estimate(self, o, selected, reserve, policy, estimate, scan, apply, can_apply, decisions,
                        billing_errors):
        login = o["login"]
        stale = self._stale(scan)
        # Older totals can justify moving to the pool only when observed usage alone calls for it. Each repository
        # must have its own worker online for its own fleet decision; a sibling's worker does not count.
        supports_pool = estimate is not None and any(
            self.pool_online(repo["full_name"])
            and self._target(o, reserve, estimate.known, True, self._repo_last_target(o, repo))[0] == "fleet"
            for repo in selected)
        usable = None if stale and not supports_pool else estimate
        used, calibrated = self._estimated_usage(login, usable, billing_errors.get(login), apply, stale)
        observation = (RoutingObservation(scan.cutoff, o["usage_mode"] or "auto", scan,
                                          estimate.known if supports_pool else None, reserve,
                                          calibrated, policy)
                       if scan else None)
        decisions[login] = self._route(o, selected, apply, reserve, can_apply, used, "estimated",
                                       observation=observation)

    def _update_calibration(self, login, scan):
        cutoff = scan.cutoff if scan else self.ledger.pending_cutoff(login)
        if cutoff is None:
            self._covered_billing_samples.pop(login, None)
            return
        candidates = (self._billing_samples.get(login), self._covered_billing_samples.get(login))
        # A reading taken before a repository was replaced or the scope changed says nothing about the new scope.
        scope = scan.scope if scan else self.ledger.scope(login)
        covered = [sample for sample in candidates if sample is not None and sample.observed_at <= cutoff
                   and usage_ledger.month_key(sample.observed_at) == usage_ledger.month_key(cutoff)
                   and sample.scope == scope]
        if not covered:
            return
        sample = max(covered, key=lambda item: item.observed_at)
        if scan is None:
            self._covered_billing_samples[login] = sample
            return

        estimate = self.ledger.summary(login, through=sample.observed_at, repos=scan.repos)
        if not estimate["unknown_minutes"]:
            self.ledger.calibrate(login, sample.used, estimate["quota_minutes"], scan.scope,
                                  observed_at=sample.observed_at)
        self._covered_billing_samples.pop(login, None)
        latest = self._billing_samples.get(login)
        if latest is not None and latest.observed_at <= scan.cutoff:
            self._billing_samples.pop(login, None)

    def _billing(self, login, period, organization=False):
        visibility = {name.casefold(): bool(row["private"]) for row in self.db.q(
            "SELECT name, full_name, private FROM repos WHERE owner=?", (login,))
            for name in (row["name"], row["full_name"])}
        try:
            if organization:
                usage = self.gh.org_billing_usage(login, period.year, period.month)
                # Same shape as the personal report (usageItems), plus organizationName on each item.
                if isinstance(usage, dict) and isinstance(usage.get("usageItems"), list) and any(
                        isinstance(item, dict) and "organizationName" in item
                        and str(item["organizationName"]).casefold() != login.casefold()
                        for item in usage["usageItems"]):
                    raise ValueError("billing items for another organization")
            else:
                usage = self.gh.billing_usage(login, period.year, period.month)
            if usage_ledger.month_key(self.now()) != period.strftime("%Y-%m"):
                return None, "billing month changed during read"
            if not isinstance(usage, dict) or any(
                key in usage and str(usage[key]) != str(expected)
                for key, expected in (("year", period.year), ("month", period.month))
            ):
                raise ValueError("unexpected billing period")
            used = hosted_minutes(usage, visibility, bool(self.cfg.get("self_hosted_counts_against_quota", False)),
                                  bool(self.cfg.get("apply_sku_multipliers", True)), period=period)
        except (GHError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as e:
            status = e.status if isinstance(e, GHError) else "invalid response"
            if organization and status in (403, 404):
                return None, (f"organization billing unreadable (HTTP {status}): an organization owner must accept "
                              "the App's Organization Administration (read) permission on this installation")
            return None, f"billing usage unreadable ({status})"
        return used, None

    def _enabled_repos(self, o):
        if not o["enabled"]:
            return []
        return self.db.q("""SELECT * FROM repos WHERE owner=? AND enabled=1 AND private=1
                            AND accessible=1 AND archived=0""", (o["login"],))

    def _routed_repos(self, o):
        return [r for r in self._enabled_repos(o) if r["workflow_verified"]]

    @staticmethod
    def _policy(o, repos):
        """Settings that shape the routing decision; a change before the write invalidates it."""
        return (o["enabled"], o["usage_mode"], o["allowance_minutes"], o["reserve_minutes"], o["hysteresis_minutes"],
                tuple((r["full_name"], r["concurrent_jobs"], r["expected_job_minutes"]) for r in repos))

    def _estimated_usage(self, login, estimate, billing_error, apply, stale):
        """Return the usage to route on and whether it depends on a valid calibration."""
        coverage = self.ledger.coverage(login)
        if billing_error is None:
            self._usage_alert(login, "usage estimate unavailable" if estimate is None else None, apply)
            if estimate is not None:
                if stale:
                    return estimate.known, False
                margin = float(usage_ledger.settings(self.cfg)["uncalibrated_margin"])
                return estimate.estimate(coverage, margin), False
        else:
            if estimate is not None and coverage is not None:
                self._usage_alert(login, f"{billing_error}; routing on calibrated estimate", apply)
                return (estimate.known, False) if stale else (estimate.estimate(coverage, 0), True)
            self._usage_alert(login, billing_error, apply)
        return None, False

    def _repo_last_target(self, owner, repo):
        """Where a repository is routed now: its own CI_RUNNER value, or the owner's last target if unrecognised.

        Hysteresis must read this per repository. The owner row keeps only the last repository written, so a sibling's
        write would otherwise move this repository's threshold.
        """
        value = repo["ci_runner"]
        if value == fleet_value(self.cfg.get("fleet_labels")):
            return "fleet"
        if value == HOSTED:
            return "hosted"
        return owner["last_target"] or None

    def _target(self, owner, reserve, used, online, last_target, repo=None, without_worker="always"):
        enabled = online or repo is None or (without_worker == "if-enabled" and self.pool_enabled(repo))
        return decide(owner["allowance_minutes"], used, reserve, last_target or "hosted",
                      owner["hysteresis_minutes"], online, used is not None, last_target,
                      without_worker, enabled)

    def _write_allowed(self, owner, repo, github_id, target, can_apply, observation, deadline=True,
                       needs_pool=False):
        """Whether a write may still go out. The cycle deadline applies only to writes, not to the read before them.

        needs_pool marks a pool decision that holds only while a worker can still serve the repository: "online" for a
        decision taken with allowance left, "enabled" for an exhausted allowance under pool_without_worker=if-enabled.
        Under pool_without_worker=always an exhausted allowance routes to the pool without one (queued beats blocked).
        """
        if deadline and self._deadline_passed():
            return False
        if can_apply is not None and not can_apply():
            return False
        if needs_pool == "online" and not self.pool_online(repo):
            return False
        if needs_pool == "enabled" and not self.pool_online(repo) and not self.pool_enabled(repo):
            return False
        if usage_ledger.month_key(observation.observed_at) != usage_ledger.month_key(self.now()):
            return False
        if observation.scan is not None:
            if not self.ledger.is_current(owner, observation.scan):
                return False
            stale = self.now() - observation.scan.cutoff > self.cfg.get("router_interval_s", 600)
            if stale:
                # Re-decide on observed usage with the pool online now; never write hosted from stale totals,
                # and never send new jobs to a pool with no machine to run them.
                current = self.db.one("SELECT * FROM owners WHERE login=?", (owner,))
                current_repo = self.db.one("SELECT ci_runner FROM repos WHERE full_name=?", (repo,))
                if (target != "fleet" or observation.known_used is None or current is None or current_repo is None
                        or not self.pool_online(repo)
                        or self._target(current, observation.reserve, observation.known_used,
                                        self.pool_online(repo),
                                        self._repo_last_target(current, current_repo))[0] != "fleet"):
                    return False
        if observation.calibrated and self.ledger.coverage(owner) is None:
            return False
        if observation.policy is not None:
            current = self.db.one("SELECT * FROM owners WHERE login=?", (owner,))
            if current is None or self._policy(current, self._routed_repos(current)) != observation.policy:
                return False
        return self.db.one("""SELECT 1 FROM repos r JOIN owners o ON r.owner=o.login
                              WHERE r.full_name=? AND r.owner=? AND r.github_id IS ? AND o.enabled=1 AND r.enabled=1
                                AND COALESCE(o.usage_mode,'auto')=?
                                AND r.private=1 AND r.accessible=1 AND r.archived=0 AND r.workflow_verified=1""",
                           (repo, owner, github_id, observation.usage_mode)) is not None

    def _send_routing_write(self, login, repo, github_id, value, allowed):
        """Persist the write intent, send the write, and classify its outcome. True only for a confirmed write.

        A write for a repository whose earlier unsettled intent is still inside the grace period is not sent: that
        earlier write may still land, and a second one could leave the repository with the older value.

        A refusal or an HTTP 4xx rejection means nothing changed, so the intent is dropped. A lost connection or a
        5xx response may or may not have applied, so the intent is kept as ambiguous. Any other exception leaves
        the intent 'sending' for the next cycle to reconcile.
        """
        earlier = self.db.one("SELECT started_at FROM routing_write_intents WHERE repo=?", (repo,))
        if earlier is not None and self.now() - earlier["started_at"] < FENCE_GRACE_SECONDS:
            return False  # The earlier unsettled write may still land; this one waits for the grace period.
        if self.db.one("SELECT 1 FROM recovery_write_fences WHERE repo=?", (repo,)) is not None:
            return False  # A hosted recovery PATCH may still land; a pool write now would be overwritten or overwrite it.
        self._begin_write_intent(login, repo, github_id, value)
        try:
            sent = self.gh.set_variable(login, repo, value, allow=allowed)
        except RateLimited:
            self._drop_write_intent(repo)
            raise
        except GHError as error:
            if 400 <= error.status < 500 or "credential unavailable" in str(error):
                self._drop_write_intent(repo)
            else:
                self._ambiguous_write(repo, f"the request failed without a confirmed result (HTTP {error.status})")
            raise
        if not sent:
            self._drop_write_intent(repo)
        return sent

    def _apply_route(self, login, repo, github_id, target, value, reason, can_apply, observation, *,
                     without_worker, needs_pool):
        def allowed(deadline=True):
            # Read the database again: an observation taken earlier in this pass may be out of date.
            return (self.without_worker() == without_worker
                    and self._write_allowed(login, repo, github_id, target, can_apply, observation, deadline, needs_pool))

        def refused():
            # Deferred only when the deadline alone stopped the write; any other refusal means the inputs changed.
            if self._deadline_passed() and allowed(deadline=False):
                return False, f"{reason}; {DEFERRED}"
            return False, f"{reason}; routing inputs changed before write"
        if not allowed(deadline=False):
            return refused()
        try:
            self.gh.require_private_repo(login, repo, github_id)
            live = self.gh.get_variable(login, repo)
            changed = live != value
            if not allowed(deadline=changed):
                return refused()
            if changed:
                if not self._send_routing_write(login, repo, github_id, value, allowed):
                    return refused()
                self._confirm_write(login, repo, github_id, value)
            self.db.x("UPDATE repos SET ci_runner=? WHERE full_name=?", (value, repo))
            self.db.x("UPDATE owners SET last_target=? WHERE login=?", (target, login))
            self.db.resolve_alert("variable-write", repo)
        except RateLimited:
            return False, f"{reason}; deferred until the GitHub rate limit allows it"
        except GHError as e:
            detail = f"{reason}; write failed (HTTP {e.status})"
            self.db.raise_alert("variable-write", repo, detail, self.notify)
            return False, detail
        return changed, reason

    @staticmethod
    def _needs_pool(target, remaining, without_worker):
        """What must still hold at write time for a pool decision (see _write_allowed)."""
        if target != "fleet":
            return None
        if remaining > 0:
            return "online"
        return {"always": None, "if-enabled": "enabled", "never": "online"}[without_worker]

    def _owner_scope_offline(self, o, reserve, used):
        """Whether any repository in the owner's full routed scope is exhausted with no eligible worker."""
        if used is None or o["allowance_minutes"] - used > 0:
            return False
        return any(not self.pool_online(repo["full_name"]) for repo in self._routed_repos(o))

    def _route(self, o, repos, apply, reserve, can_apply, used, source, *, observation=None):
        login = o["login"]
        if observation is not None and (usage_ledger.month_key(observation.observed_at)
                                        != usage_ledger.month_key(self.now())):
            used = None  # The billing month ended after the reading; its balance no longer applies.
        usage_known = used is not None
        remaining = o["allowance_minutes"] - used if usage_known else None
        self.db.x("UPDATE owners SET used=?, remaining=?, reserve=?, checked_at=?, usage_source=? WHERE login=?",
                  (used, remaining, reserve, self.now(), source if usage_known else "", login))
        if not repos:
            return []
        without_worker = self.without_worker()
        online_by_repo = {repo["full_name"]: self.pool_online(repo["full_name"]) for repo in repos}
        targets = {}
        for repo in repos:
            targets[repo["full_name"]] = self._target(
                o, reserve, used, online_by_repo[repo["full_name"]], self._repo_last_target(o, repo),
                repo["full_name"], without_worker)
        if usage_known:
            # Alert whether the repository queues on the pool or pool_without_worker kept it hosted: either way its
            # jobs cannot run until a worker is back or the allowance resets.
            exhausted_without_eligible_worker = not all(online_by_repo.values())
            if exhausted_without_eligible_worker and remaining <= 0:
                self.db.raise_alert("fleet-offline", login, f"{login}: allowance exhausted and no pool machine online",
                                    self.notify if apply else None)
            elif remaining > 0 or not self._owner_scope_offline(o, reserve, used):
                # A filtered run sees only its own repositories; clear the owner alert only when no sibling is unserved.
                self.db.resolve_alert("fleet-offline", login)
        res = []
        # Repositories the deadline deferred go first, earliest deferral first, so a fixed write budget cannot starve
        # the later ones.
        for r in sorted(repos, key=lambda repo: ((login, repo["full_name"]) not in self._deferred,
                                                 self._deferred.get((login, repo["full_name"]), 0))):
            target, reason = targets[r["full_name"]]
            if source == "estimated":
                reason = f"estimated usage; {reason}"
            value = HOSTED if target == "hosted" else fleet_value(self.cfg.get("fleet_labels"))
            changed = usage_known and r["ci_runner"] != value
            wrote = False
            detail = reason
            if usage_known and apply:
                changed, detail = self._apply_route(
                    login, r["full_name"], r["github_id"], target, value, reason, can_apply, observation,
                    without_worker=without_worker, needs_pool=self._needs_pool(target, remaining, without_worker))
                wrote = changed
            if apply:
                if detail.endswith(DEFERRED):
                    if (login, r["full_name"]) not in self._deferred:
                        self._deferred[(login, r["full_name"])] = next(self._deferral_seq)
                else:
                    self._deferred.pop((login, r["full_name"]), None)
            row = {"ts": self.now(), "owner": login, "repo": r["full_name"], "target": target,
                   "reason": detail,
                   "allowance": o["allowance_minutes"], "used": used, "reserve": reserve, "remaining": remaining,
                   "applied": 1 if wrote else 0, "value": value, "changed": changed}
            # log on change; dry-run repeats are logged at most hourly so the table stays readable
            last = self.db.one("SELECT target, ts FROM decisions WHERE repo=? ORDER BY id DESC LIMIT 1", (r["full_name"],))
            repeat = last and last["target"] == target and self.now() - last["ts"] < 3600
            if (changed and apply) or (not apply and not repeat):
                self.db.x("INSERT INTO decisions(ts,owner,repo,target,reason,allowance,used,reserve,remaining,applied) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (row["ts"], login, r["full_name"], target, row["reason"], row["allowance"], used, reserve, remaining, row["applied"]))
            res.append(row)
        order = {r["full_name"]: index for index, r in enumerate(repos)}
        return sorted(res, key=lambda row: order[row["repo"]])  # report in the stable order
