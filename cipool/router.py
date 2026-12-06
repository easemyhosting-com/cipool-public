"""Billing router: per owner, pick hosted vs fleet and write CI_RUNNER only when it changes."""
import datetime, itertools, json, math, time
from dataclasses import dataclass
from .github import GHError, RateLimited
from .machines import machine_labels
from . import telemetry, usage as usage_ledger

HOSTED = '"ubuntu-latest"'
FLEET_DEFAULT = ["self-hosted", "fleet"]
# Share of router_interval_s after a cycle starts during which it may start variable writes.
WRITE_DEADLINE_FRACTION = 0.5
DEFERRED = "cycle write deadline passed, deferred to the next cycle"


def fleet_value(labels=None):
    return json.dumps(labels or FLEET_DEFAULT)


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


def decide(allowance, used, reserve, current, hysteresis, pool_online, usage_known=True, last=None):
    """Pure decision. Returns (target, reason). target is 'hosted' or 'fleet'."""
    if not usage_known:
        return (last or "hosted"), "usage unknown: holding existing routing"
    remaining = allowance - used
    threshold = reserve + (hysteresis if current == "fleet" else 0)
    target = "hosted" if remaining > threshold else "fleet"
    reason = f"remaining {remaining:.0f} {'>' if target == 'hosted' else '<='} threshold {threshold:.0f}"
    if target == "fleet" and not pool_online:
        if remaining > 0:
            return "hosted", reason + "; no pool machine online, allowance left -> hosted"
        return "fleet", reason + "; no pool machine online and allowance exhausted -> fleet (queued beats blocked)"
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
    def __init__(self, db, gh, cfg, notify=None, now=None):
        self.db, self.gh, self.cfg, self.notify = db, gh, cfg, notify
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

    def pool_online(self):
        machines = self.db.q("""SELECT * FROM machines WHERE enabled=1 AND slots>0 AND online=1
                             AND backoff_until<=? AND probe_checked_at>=?""",
                             (self.now(), self.now() - max(30, self.cfg.get("loop_interval_s", 15) * 3)))
        labels = {str(label).lower() for label in self.cfg.get("fleet_labels", FLEET_DEFAULT)}
        if self.cfg.get("placement", {}).get("enabled"):
            minimum = self.now() - max(30, self.cfg.get("loop_interval_s", 15) * 3)
            machines = [m for m in machines if m["capacity_checked_at"] is not None
                        and m["capacity_checked_at"] >= minimum]
        return any(labels <= set(machine_labels(m)) for m in machines)

    def run(self, apply=False, owner_filter=None, repo_filter=None, can_apply=None, *, begin_preview=None,
            rotate=True):
        """rotate=False (routing previews) leaves the account rotation of scheduled cycles unchanged."""
        with self.db.operation("router"):
            if begin_preview is not None and not begin_preview():
                return []
            return self._run(apply, owner_filter, repo_filter, can_apply, rotate and begin_preview is None)

    def _run(self, apply, owner_filter, repo_filter, can_apply, rotate=True):
        self._start_cycle()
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

    def _recover_hosted(self, apply, owner_filter, repo_filter, can_apply):
        """Retry only explicit, durable recovery intents backed by a successful CIPool write."""
        # Recovery shares the cycle's write window. Keep most of it available for ordinary routing,
        # and never start a recovery write after the full deadline.
        # Recovery runs first in every cycle, so it gets a guaranteed turn: at most 40% of the write window from its
        # start, and never past the final fifth reserved for ordinary routing. Pending intents therefore always advance,
        # and routing keeps at least 60% of the window. One read can still overrun the budget; the write guard rechecks
        # the deadline before any PATCH.
        recovery_deadline = min(self._write_deadline - self._write_window * 0.2,
                                self.now() + self._write_window * 0.4)

        def may_recover():
            return (apply and self.db.is_live() and self.now() < recovery_deadline
                    and not self._deadline_passed() and (can_apply is None or can_apply()))

        recovery_sql = """SELECT m.*,r.private,r.archived,r.accessible,r.github_id AS current_id,
                                 r.owner AS current_owner,r.full_name AS current_name
                          FROM managed_variables m LEFT JOIN repos r ON r.full_name=m.repo
                          WHERE m.recovery_pending=1"""
        identity_fields = ("owner", "github_id", "value", "current_id", "current_owner", "current_name",
                           "private", "archived", "accessible")

        def unchanged(item):
            # Discovery or a dashboard change may land while GitHub reads are outstanding. Re-read the
            # intent and the repository row so the name-addressed write cannot reach a replacement.
            row = self.db.one(recovery_sql + " AND m.repo=?", (item["repo"],))
            return row is not None and all(row[field] == item[field] for field in identity_fields)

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
            if (item["github_id"] is None or item["current_id"] != item["github_id"] or item["current_owner"] != item["owner"]
                    or item["current_name"] != item["repo"] or item["private"] != 1
                    or item["archived"] != 0 or item["accessible"] != 1):
                status = "blocked: repository identity, visibility, archive state, or access changed"
                self._recovery_status(item["repo"], status)
                continue
            try:
                if self.gh._kind(item["owner"]) != "app":
                    self._recovery_status(item["repo"], 'blocked: approved GitHub App credential unavailable; manually set the existing CI_RUNNER value to the JSON string "ubuntu-latest" (including its quote characters), then refresh inventory')
                    continue
                if not may_recover():
                    break
                self.gh.require_private_repo(item["owner"], item["repo"], item["github_id"])
                if not may_recover():
                    break
                current = self.gh.get_variable(item["owner"], item["repo"])
                if current == HOSTED:
                    self.db.x("DELETE FROM managed_variables WHERE repo=?", (item["repo"],))
                    self.db.x("UPDATE repos SET ci_runner=? WHERE full_name=?", (current, item["repo"]))
                    self.db.resolve_alert("hosted-recovery", item["repo"])
                    continue
                if current != item["value"]:
                    self._recovery_status(item["repo"], 'blocked: CI_RUNNER changed; verify the exact repository, then manually set its existing value to the JSON string "ubuntu-latest" (including its quote characters) and refresh inventory')
                    continue
                if not may_recover():
                    break
                identity_changed = []

                def may_write(item=item):
                    if not may_recover():
                        return False
                    if not unchanged(item):
                        identity_changed.append(True)
                        return False
                    return True

                if not self.gh.set_variable(item["owner"], item["repo"], HOSTED, allow=may_write, create=False):
                    if identity_changed and self.db.one(
                            "SELECT 1 FROM managed_variables WHERE repo=? AND recovery_pending=1", (item["repo"],)):
                        self._recovery_status(item["repo"], "blocked: repository identity, visibility, archive state, or access changed")
                    continue
                if not may_recover():
                    continue
                observed = self.gh.get_variable(item["owner"], item["repo"])
                if observed != HOSTED:
                    self._recovery_status(item["repo"], 'blocked: hosted restore read-back did not match; verify the exact repository, then manually set the existing CI_RUNNER value to the JSON string "ubuntu-latest" (including its quote characters)')
                    continue
                self.db.x("DELETE FROM managed_variables WHERE repo=?", (item["repo"],))
                self.db.x("UPDATE repos SET ci_runner=? WHERE full_name=?", (observed, item["repo"]))
                self.db.resolve_alert("hosted-recovery", item["repo"])
            except Exception as error:
                status = f'blocked: GitHub recovery unavailable ({getattr(error, "status", "access error")}); verify the exact repository, then manually set its existing CI_RUNNER value to the JSON string "ubuntu-latest" (including its quote characters)'
                self._recovery_status(item["repo"], status)

    def _recovery_status(self, repo, detail):
        self.db.x("UPDATE managed_variables SET recovery_status=? WHERE repo=?", (detail, repo))
        self.db.raise_alert("hosted-recovery", repo, detail, self.notify)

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
            if estimate is not None and self._estimate_supports_write(o, reserve, estimate, previous):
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

    def _estimate_supports_write(self, o, reserve, estimate, scan):
        """Fresh totals can route either way; older totals only move to an online pool on observed usage."""
        return not self._stale(scan) or (self.pool_online()
                                         and self._target(o, reserve, estimate.known, True)[0] == "fleet")

    def _route_estimate(self, o, selected, reserve, policy, estimate, scan, apply, can_apply, decisions,
                        billing_errors):
        login = o["login"]
        online = self.pool_online()
        stale = self._stale(scan)
        # Older totals can justify moving to the pool only when observed usage alone calls for it.
        supports_pool = (estimate is not None and online
                         and self._target(o, reserve, estimate.known, online)[0] == "fleet")
        usable = None if stale and not supports_pool else estimate
        used, calibrated = self._estimated_usage(login, usable, billing_errors.get(login), apply, stale)
        observation = (RoutingObservation(scan.cutoff, o["usage_mode"] or "auto", scan,
                                          estimate.known if supports_pool else None, reserve,
                                          calibrated, policy)
                       if scan else None)
        decisions[login] = self._route(o, selected, apply, reserve, can_apply, used, "estimated", online,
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

    @staticmethod
    def _target(owner, reserve, used, online):
        last_target = owner["last_target"] or None
        return decide(owner["allowance_minutes"], used, reserve, last_target or "hosted",
                      owner["hysteresis_minutes"], online, used is not None, last_target)

    def _write_allowed(self, owner, repo, github_id, target, can_apply, observation, deadline=True):
        """Whether a write may still go out. The cycle deadline applies only to writes, not to the read before them."""
        if deadline and self._deadline_passed():
            return False
        if can_apply is not None and not can_apply():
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
                if (target != "fleet" or observation.known_used is None or current is None
                        or not self.pool_online()
                        or self._target(current, observation.reserve, observation.known_used, True)[0] != "fleet"):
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

    def _apply_route(self, login, repo, github_id, target, value, reason, can_apply, observation):
        def allowed(deadline=True):
            # Read the database again: an observation taken earlier in this pass may be out of date.
            return self._write_allowed(login, repo, github_id, target, can_apply, observation, deadline)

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
            if changed and not self.gh.set_variable(login, repo, value, allow=allowed):
                return refused()
            if changed:
                self.db.x("""INSERT INTO managed_variables(repo,owner,github_id,value,updated_at)
                              VALUES(?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET owner=excluded.owner,
                              github_id=excluded.github_id,value=excluded.value,updated_at=excluded.updated_at""",
                          (repo, login, github_id, value, self.now()))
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

    def _route(self, o, repos, apply, reserve, can_apply, used, source, online=None, *, observation=None):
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
        if online is None:
            online = self.pool_online()
        target, reason = self._target(o, reserve, used, online)
        if usage_known:
            if source == "estimated":
                reason = f"estimated usage; {reason}"
            if target == "fleet" and not online and remaining <= 0:
                self.db.raise_alert("fleet-offline", login, f"{login}: allowance exhausted and no pool machine online",
                                    self.notify if apply else None)
            else:
                self.db.resolve_alert("fleet-offline", login)
        value = HOSTED if target == "hosted" else fleet_value(self.cfg.get("fleet_labels"))
        res = []
        # Repositories the deadline deferred go first, earliest deferral first, so a fixed write budget cannot starve
        # the later ones.
        for r in sorted(repos, key=lambda repo: ((login, repo["full_name"]) not in self._deferred,
                                                 self._deferred.get((login, repo["full_name"]), 0))):
            changed = usage_known and r["ci_runner"] != value
            wrote = False
            detail = reason
            if usage_known and apply:
                changed, detail = self._apply_route(
                    login, r["full_name"], r["github_id"], target, value, reason, can_apply, observation)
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
