"""Usage ledger: hosted-minute estimates and pool savings from Actions job history.

GitHub only shows a personal account's billed usage to that account's own user token. The ledger needs
nothing beyond the App's installation token (Actions: read): it records every finished job in the account's
private repositories, classifies the runner, rounds each job up to whole minutes, and prices it.

Three uses:
- an estimate of hosted usage when no exact reading is available (accounts that won't sign in, or an
  expired token),
- calibration: while exact readings work, the ledger's share of real usage is stored per month, so a later
  estimate can be scaled up for repositories the App cannot see,
- savings: minutes that ran on the CIPool pool, and what they would have cost on hosted runners.
"""
import datetime, itertools, json, math, re, unicodedata, urllib.parse
from collections.abc import Generator
from dataclasses import dataclass

from .github import GHError, ts

# USD per minute for GitHub-hosted standard runners (published Actions rates; override under [usage.rates_usd]).
DEFAULT_RATES = {"linux": 0.006, "linux_arm": 0.005, "linux_slim": 0.002, "windows": 0.010, "macos": 0.062}
# Weights used by the router's minute model (same as router.sku_multiplier).
ROUTER_WEIGHT = {"linux": 1, "linux_arm": 1, "linux_slim": 1, "windows": 2, "macos": 10}
HOSTED_KINDS = tuple(DEFAULT_RATES)
HOSTED_LABEL = re.compile(r"(ubuntu|windows|macos)-(latest|[0-9]+(?:\.[0-9]+)?)(-vs2026)?(?:-(arm|arm64|intel))?")
XCODE_LABEL = re.compile(r"xcode-[0-9]+(?:\.[0-9]+)?")  # standard macOS images named by Xcode version
MAX_COVERAGE = 1.05  # per-minute rounding can put the ledger slightly above billing
MAX_NAME = 200      # workflow and job names come from repository files; store a bounded, printable copy
MAX_LABEL = 100
MAX_LABELS = 20
DAY = 86400
# Allow 35 days for the initial workflow and 30 more to start a rerun.
# Even after that horizon, an unfinished attempt keeps its creation range open.
HISTORY_LOOKBACK = (30 + 35) * DAY

DEFAULTS = {
    "enabled": True,
    "uncalibrated_margin": 0.25,   # estimate mode without calibration adds this share
    "calibration_max_age_days": 45,
    "min_coverage": 0.5,           # below this share of real usage the ledger is not trusted as a fallback
    "min_calibration_minutes": 30, # exact readings smaller than this are too noisy to calibrate against
    "max_requests_per_cycle": 300, # bounds ledger pages across accounts in each router cycle
    "rates_usd": DEFAULT_RATES,
}



def settings(cfg):
    merged = {**DEFAULTS, **(cfg.get("usage") or {})}
    merged["rates_usd"] = {**DEFAULT_RATES, **((cfg.get("usage") or {}).get("rates_usd") or {})}
    return merged


def validate_settings(cfg):
    """Reject `[usage]` values that would silently change collection, calibration or routing."""
    opts = settings(cfg)

    def number(key, low, high=math.inf, low_open=False):
        value = opts[key]
        if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"usage.{key} must be a finite number")
        if value < low or (low_open and value == low) or value > high:
            raise ValueError(f"usage.{key} is out of range")

    if type(opts["enabled"]) is not bool:
        raise ValueError("usage.enabled must be true or false")
    number("uncalibrated_margin", 0)
    number("calibration_max_age_days", 0, low_open=True)
    number("min_coverage", 0, 1, low_open=True)
    number("min_calibration_minutes", 0)
    for key in ("max_requests_per_cycle", "max_runs_per_cycle"):
        value = opts.get(key, 1)
        if type(value) is not int or value < 1:
            raise ValueError(f"usage.{key} must be a positive whole number")
    rates(opts)


def rates(opts):
    """Per-minute USD rates as numbers. Raises ValueError for a rate that is not a non-negative number."""
    out = {}
    for kind, rate in opts["rates_usd"].items():
        try:
            value = float(rate)
        except (TypeError, ValueError):
            raise ValueError(f"usage rate for {kind} is not a number") from None
        if type(rate) is bool or not math.isfinite(value) or value < 0:
            raise ValueError(f"usage rate for {kind} is not a non-negative number")
        out[kind] = value
    return out


def classify(labels, runner_name, fleet_labels):
    """Return the runner kind for a job: a hosted kind, 'pool' (CIPool runner) or 'self_hosted' (other)."""
    lab = {str(x).lower() for x in labels or []}
    fleet = {str(x).lower() for x in fleet_labels or []}
    if (runner_name or "").startswith("cipool-") or (fleet and fleet <= lab):
        return "pool"
    if "self-hosted" in lab:
        return "self_hosted"
    if "ubuntu-slim" in lab:
        return "linux_slim"
    for label in sorted(lab):
        if XCODE_LABEL.fullmatch(label):
            return "macos"
        match = HOSTED_LABEL.fullmatch(label)
        if match:
            platform, _, visual_studio, variant = match.groups()
            if visual_studio and platform != "windows":
                continue
            if platform == "ubuntu":
                return "linux_arm" if variant in ("arm", "arm64") else "linux"
            return platform
    return "unknown"


def clean_text(value, limit=MAX_NAME):
    """A printable, length-capped copy of an untrusted name. Control and format characters are dropped."""
    if not isinstance(value, str):
        return ""
    text = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp"))
    return text.strip()[:limit]


def clean_labels(labels):
    """A JSON array of at most MAX_LABELS cleaned runner labels."""
    if not isinstance(labels, list):
        return "[]"
    out = [clean_text(label, MAX_LABEL) for label in labels[:MAX_LABELS] if isinstance(label, str)]
    return json.dumps([label for label in out if label])


def labels_settled(stored):
    """True if the stored labels are certainly all the job had, so fetching it again cannot tell more."""
    labels = json.loads(stored or "[]")
    return 0 < len(labels) < MAX_LABELS and all(len(label) < MAX_LABEL for label in labels)


def billable_minutes(started_at, completed_at):
    """GitHub bills each job in whole minutes, rounded up. Missing or negative durations bill nothing."""
    if started_at is None or completed_at is None or completed_at <= started_at:
        return 0
    return int(math.ceil((completed_at - started_at) / 60))


def runner_group(kind):
    if kind in ROUTER_WEIGHT:
        return "hosted"
    return "self_hosted" if kind in ("pool", "self_hosted") else "unknown"


def job_timing(job, kind, started, ended):
    """Only assigned jobs with execution timestamps contribute elapsed time."""
    runner_id = job.get("runner_id")
    assigned = runner_id > 0 if type(runner_id) is int else bool(job.get("runner_name"))
    if not assigned or started is None or ended is None or ended < started:
        return "", None, None
    created = job.get("created_at")
    try:
        queued = ts(created) if isinstance(created, str) else None
    except (ValueError, OverflowError, OSError):
        queued = None
    return runner_group(kind), ended - started, started - queued if queued is not None and queued <= started else None


def job_finished(job):
    """GitHub can leave `status` at in_progress on a job that ended; a running job has no conclusion or end time."""
    return job["status"] == "completed" or bool(job.get("conclusion") and job.get("completed_at"))


def month_key(now):
    d = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return f"{d.year:04d}-{d.month:02d}"


def month_start(now):
    d = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return datetime.datetime(d.year, d.month, 1, tzinfo=datetime.timezone.utc).timestamp()


def effective_used(raw, coverage, margin):
    """Scale a raw estimate by measured coverage, or add a safety margin when there is none."""
    if coverage:
        return raw / coverage
    return raw * (1 + margin)


class RequestBudget:
    def __init__(self, cfg):
        opts = cfg.get("usage") or {}
        # Honor the former setting as a request cap when the new option is absent.
        default = opts.get("max_runs_per_cycle", DEFAULTS["max_requests_per_cycle"])
        self.remaining = max(1, int(opts.get("max_requests_per_cycle", default)))

    def take(self):
        if self.remaining == 0:
            return False
        self.remaining -= 1
        return True


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class FrozenHistory:
    version: str
    windows: dict[str, int]  # inclusive upper bounds starting at the month's lookback boundary
    unknown_rechecked: set[str]

    def marker(self, month):
        # Older releases can rebuild windows without touching this column.
        return json.dumps({"version": self.version, "month": int(month), "windows": self.windows,
                           "repos": sorted(self.unknown_rechecked)})


@dataclass
class Scan:
    month: float
    repos: tuple[str, ...]
    cutoff: int
    rechecking: bool
    pages: Generator
    path: str | None
    scope: tuple = ()
    frozen: FrozenHistory | None = None


@dataclass(frozen=True)
class CompletedScan:
    cutoff: int
    repos: tuple[str, ...]
    scope: tuple = ()  # (full_name, GitHub repository id) pairs; a reused name gets a new id


class Ledger:
    def __init__(self, db, gh, cfg, now):
        self.db, self.gh, self.cfg, self.now = db, gh, cfg, now
        self._pending = {}
        self._uncertain = set()  # owners whose current scan stored an executed job without a duration

    # --- collection -----------------------------------------------------------
    def scope(self, owner):
        """(full_name, GitHub repository id) pairs the ledger currently covers for the owner."""
        return self._scope(owner)

    def _scope(self, owner):
        return tuple((row["full_name"], row["github_id"]) for row in self.db.q(
            "SELECT full_name, github_id FROM repos WHERE owner=? AND private=1 AND accessible=1 ORDER BY full_name",
            (owner,)))

    def is_current(self, owner, scan):
        scope = self._scope(owner)
        return (month_start(scan.cutoff) == month_start(self.now()) and scan.scope == scope
                and scan.repos == tuple(repo for repo, _ in scope))

    def pending_cutoff(self, owner):
        scan = self._pending.get(owner)
        return scan.cutoff if scan is not None else None

    def sync(self, owner, budget=None):
        """Return the cutoff and repository scope once the scan and any catch-up pass finish."""
        if budget is None:
            budget = RequestBudget(self.cfg)
        scope = self._scope(owner)
        repos = tuple(repo for repo, _ in scope)
        now = int(self.now())
        month = month_start(now)
        scan = self._pending.get(owner)
        if not repos:
            self._pending.pop(owner, None)
            return None
        try:
            if scan is None or scan.month != month or scan.scope != scope or scan.cutoff > now:
                scan = self._start_scan(owner, repos, scope, month, now)
            while True:
                self._pending[owner] = scan
                while scan.path is not None:
                    if not budget.take():
                        return None
                    try:
                        _, data = self.gh.request(owner, "GET", scan.path, backoff="ledger")
                    except GHError as e:
                        # A deleted run may disappear between listing runs and listing its jobs.
                        if e.status in (404, 410) and "/jobs?" in scan.path:
                            self._pending.pop(owner, None)
                        return None
                    try:
                        scan.path = scan.pages.send(data)
                    except StopIteration:
                        scan.path = None

                finished = self.now()
                if month_start(finished) != month or self._scope(owner) != scope:
                    break
                exceeded_interval = finished - scan.cutoff > self.cfg.get("router_interval_s", 600)
                if owner in self._uncertain:
                    # A job ran but GitHub omitted its start time; its minutes are unknown until a later scan.
                    break
                if scan.frozen and not self._save_frozen(owner, scan):
                    # Discovery invalidated the cache, even if the scope has since returned.
                    break
                if scan.rechecking or (scan.cutoff == now and not exceeded_interval):
                    self._pending.pop(owner, None)
                    return CompletedScan(scan.cutoff, repos, scope)
                # Freeze a newer cutoff once. Catch-up may itself span cycles and remain budgeted.
                # Relisting open history catches newer runs and reruns that are still eligible.
                scan = self._start_scan(owner, repos, scope, month, int(finished), rechecking=True)
        except (GHError, KeyError, TypeError, ValueError):
            pass
        except BaseException:
            # A database error can end the page generator; a later cycle must start a new scan, not resume it.
            self._pending.pop(owner, None)
            self._uncertain.discard(owner)
            raise
        self._pending.pop(owner, None)
        self._uncertain.discard(owner)
        return None

    def _start_scan(self, owner, repos, scope, month, cutoff, rechecking=False):
        self._uncertain.discard(owner)
        self._reclassify(owner, month)
        start = int(month) - HISTORY_LOOKBACK
        # Advance the stable boundary once per UTC day.
        freeze_through = cutoff // DAY * DAY - HISTORY_LOOKBACK - 1
        frozen = None
        if any(github_id is not None for _, github_id in scope):
            frozen = self._load_frozen(owner, int(month), cutoff, start, freeze_through)
        pages = self._scan(scope, owner, start, cutoff, frozen, freeze_through)
        return Scan(month, repos, cutoff, rechecking, pages, next(pages, None), scope, frozen)

    def _reclassify(self, owner, month):
        """Apply the current rules to this month's unknown jobs from their stored labels, without asking GitHub."""
        fleet = self.cfg.get("fleet_labels") or []
        for row in self.db.q("""SELECT DISTINCT labels FROM usage_jobs WHERE owner=? AND kind='unknown'
                                AND completed_at>=?""", (owner, month)):
            if not labels_settled(row["labels"]):
                continue  # a cut label could match a rule the original does not
            kind = classify(json.loads(row["labels"]), None, fleet)
            if kind != "unknown":
                self.db.x("""UPDATE usage_jobs SET kind=?, timing_runner=CASE WHEN timing_runner='unknown' THEN ?
                               ELSE timing_runner END
                             WHERE owner=? AND kind='unknown' AND completed_at>=? AND labels=?""",
                          (kind, runner_group(kind), owner, month, row["labels"]))

    def _load_frozen(self, owner, month, cutoff, start, freeze_through):
        self.db.x("""INSERT INTO usage_frozen_history(owner,month) VALUES(?,?)
                     ON CONFLICT(owner) DO UPDATE SET month=excluded.month,version=excluded.version,
                       scan_cutoff=excluded.scan_cutoff,windows=excluded.windows,
                       unknown_rechecked='[]'
                     WHERE usage_frozen_history.month<>excluded.month OR usage_frozen_history.scan_cutoff>?""",
                  (owner, month, cutoff))
        row = self.db.one("SELECT version,month,windows,unknown_rechecked FROM usage_frozen_history WHERE owner=? AND month=?",
                          (owner, month))
        if row is None:
            return None
        try:
            windows = json.loads(row["windows"])
        except (TypeError, ValueError):
            windows = None
        if isinstance(windows, dict) and all(type(end) is int and start <= end <= freeze_through
                                            and (end + 1) % DAY == 0 for end in windows.values()):
            try:
                marker = json.loads(row["unknown_rechecked"] or "null")
            except (TypeError, ValueError):
                marker = None
            rechecked = set()
            if (isinstance(marker, dict) and marker.get("version") == row["version"]
                    and marker.get("month") == row["month"] and marker.get("windows") == windows
                    and isinstance(marker.get("repos"), list)
                    and all(isinstance(repo, str) for repo in marker["repos"])):
                rechecked = set(marker["repos"])
            return FrozenHistory(row["version"], windows, rechecked)
        # This is derived data. Drop a bad entry and collect from GitHub again.
        self.db.x("DELETE FROM usage_frozen_history WHERE owner=? AND version=?", (owner, row["version"]))
        return None

    def _save_frozen(self, owner, scan):
        return self.db.x("""UPDATE usage_frozen_history SET windows=?,scan_cutoff=?,unknown_rechecked=?
                            WHERE owner=? AND version=?""",
                         (json.dumps(scan.frozen.windows), scan.cutoff, scan.frozen.marker(scan.month), owner,
                          scan.frozen.version))

    def _scan(self, scope, owner, start, end, frozen, freeze_through):
        for repo, github_id in scope:
            if frozen is None or github_id is None or freeze_through < start:
                yield from self._scan_window(owner, repo, start, end)
                continue
            frozen_through = frozen.windows.get(repo)
            if repo not in frozen.unknown_rechecked and frozen_through is not None and self._unsettled(self.db.q(
                """SELECT DISTINCT labels FROM usage_jobs WHERE owner=? AND repo=? AND completed_at>=?
                   AND kind='unknown' AND minutes>0""", (owner, repo, month_start(end)))
            ):
                # Older collectors could freeze a range containing jobs they had not classified.
                frozen.windows.pop(repo)
                frozen.unknown_rechecked.add(repo)
                self.db.x("""UPDATE usage_frozen_history SET unknown_rechecked=?,windows=?
                             WHERE owner=? AND version=?""",
                          (frozen.marker(month_start(end)), json.dumps(frozen.windows), owner, frozen.version))
            verified_through = frozen.windows.get(repo, start - 1)
            if verified_through < freeze_through:
                complete = yield from self._scan_window(owner, repo, verified_through + 1, freeze_through)
                if complete:
                    frozen.windows[repo] = freeze_through
            yield from self._scan_window(owner, repo, freeze_through + 1, end)

    def _scan_window(self, owner, repo, start, end):
        """Partition a filtered listing before hitting GitHub's 1,000-run limit."""
        base = f"/repos/{repo}/actions/runs"
        window = urllib.parse.quote(f"{_iso(start)}..{_iso(end)}")
        runs = yield from self._pages(f"{base}?created={window}", "workflow_runs", limit=1000)
        if runs is None:
            if start == end:
                raise GHError(0, "workflow run listing exceeds GitHub's limit in one second")
            middle = (start + end) // 2
            left = yield from self._scan_window(owner, repo, start, middle)
            right = yield from self._scan_window(owner, repo, middle + 1, end)
            return left and right
        if len(runs) > 100:
            # GitHub's offset pages can shift even when the total count stays constant.
            verification = yield from self._pages(f"{base}?created={window}", "workflow_runs", limit=1000)
            if verification is None or [r["id"] for r in runs] != [r["id"] for r in verification]:
                raise GHError(0, "workflow run listing changed during pagination")
            runs = verification
        all_completed = True
        for run in runs:
            recorded = self.db.one("SELECT 1 FROM usage_runs WHERE run_id=? AND run_attempt=? AND repo=?",
                                   (run["id"], run["run_attempt"], repo))
            if recorded and not self._jobs_need_backfill(owner, repo, run["id"]):
                all_completed = all_completed and run["status"] == "completed"
                continue
            jobs = yield from self._pages(f"{base}/{run['id']}/jobs?filter=all", "jobs")
            if not self._ingest_run(owner, repo, run, jobs):
                all_completed = False
            if recorded:
                # Missing jobs may have been deleted in GitHub. Do not fetch them again for backfill.
                self.db.x("""UPDATE usage_jobs SET workflow=COALESCE(workflow,''),
                               job_name=COALESCE(job_name,''), labels=COALESCE(labels,'[]'),
                               timing_runner=COALESCE(timing_runner,'')
                               WHERE run_id=? AND repo=? AND (workflow IS NULL OR timing_runner IS NULL)""",
                          (run["id"], repo))
        return all_completed

    def _jobs_need_backfill(self, owner, repo, run_id):
        """Fetch older records again within the current billing month and the usual request budget.

        An unknown job with settled labels is not fetched: a finished job's labels do not change (see _reclassify).
        """
        rows = self.db.q("""SELECT DISTINCT workflow IS NULL OR timing_runner IS NULL AS missing, labels FROM usage_jobs
                            WHERE owner=? AND repo=? AND run_id=? AND completed_at>=?
                              AND (workflow IS NULL OR timing_runner IS NULL OR (kind='unknown' AND minutes>0))""",
                         (owner, repo, run_id, month_start(self.now())))
        return any(row["missing"] for row in rows) or self._unsettled(rows)

    @staticmethod
    def _unsettled(rows):
        return any(not labels_settled(row["labels"]) for row in rows)

    @staticmethod
    def _pages(path, key, limit=None):
        items, ids, expected = [], set(), None
        for page in itertools.count(1):
            data = yield f"{path}&per_page=100&page={page}"
            batch = data.get(key) if isinstance(data, dict) else None
            total = data.get("total_count") if isinstance(data, dict) else None
            if not isinstance(batch, list) or type(total) is not int or total < 0:
                raise GHError(0, "invalid GitHub collection")
            if limit is not None and total >= limit:
                return None
            if expected is None:
                expected = total
            if total != expected:
                raise GHError(0, "GitHub collection changed during pagination")
            for item in batch:
                if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] in ids:
                    raise GHError(0, "invalid or duplicate GitHub collection item")
                items.append(item)
                ids.add(item["id"])
            if len(items) == expected:
                return items
            if len(items) > expected or len(batch) != 100:
                raise GHError(0, "incomplete GitHub collection")

    def _ingest_run(self, owner, repo, run, jobs):
        fleet = self.cfg.get("fleet_labels") or []
        unidentified = incomplete = False
        for job in jobs:
            if not job_finished(job):
                continue
            kind = classify(job.get("labels"), job.get("runner_name"), fleet)
            started_at, completed_at = job.get("started_at"), job.get("completed_at")
            if any(value is not None and not isinstance(value, str) for value in (started_at, completed_at)):
                raise GHError(0, "job timestamps must use GitHub's timestamp format")
            started, ended = ts(started_at), ts(completed_at)
            # GitHub has reported finished jobs that completed before they started. Their minutes cannot be known;
            # counting none keeps one such job from stopping the account's whole ledger on every scan.
            inverted = started is not None and ended is not None and ended < started
            # An executed job reported without its start or end time is collected again on a later scan.
            unassigned = job.get("runner_id") == 0 and not job.get("runner_name")
            executed = (not unassigned and (started is None or ended is None)
                        and job.get("conclusion") not in ("skipped", "cancelled"))
            incomplete |= executed
            if unassigned or inverted or ended is None:
                minutes = 0
            else:
                minutes = billable_minutes(started, ended)
            if inverted or ended is None:
                timing_runner, run_seconds, queue_seconds = "", None, None
            else:
                timing_runner, run_seconds, queue_seconds = job_timing(job, kind, started, ended)
            # Names are untrusted repository content. A missing name is stored as '' so it is not fetched again.
            self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,
                                                workflow,job_name,labels,timing_runner,run_seconds,queue_seconds)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET repo=excluded.repo,
                           kind=CASE WHEN usage_jobs.kind='unknown' THEN excluded.kind ELSE usage_jobs.kind END,
                           minutes=CASE WHEN usage_jobs.minutes=0 THEN excluded.minutes ELSE usage_jobs.minutes END,
                           completed_at=COALESCE(usage_jobs.completed_at,excluded.completed_at),
                           workflow=COALESCE(usage_jobs.workflow,excluded.workflow),
                           job_name=COALESCE(usage_jobs.job_name,excluded.job_name),
                           labels=COALESCE(usage_jobs.labels,excluded.labels),
                           timing_runner=CASE WHEN usage_jobs.timing_runner='unknown'
                             THEN COALESCE(NULLIF(excluded.timing_runner,''),usage_jobs.timing_runner)
                             ELSE COALESCE(NULLIF(usage_jobs.timing_runner,''),excluded.timing_runner) END,
                           run_seconds=COALESCE(usage_jobs.run_seconds,excluded.run_seconds),
                           queue_seconds=COALESCE(usage_jobs.queue_seconds,excluded.queue_seconds)
                         WHERE usage_jobs.owner=excluded.owner AND usage_jobs.run_id=excluded.run_id""",
                      (job["id"], run["id"], job.get("run_attempt") or run["run_attempt"], owner, repo,
                       kind, minutes, ended, clean_text(job.get("workflow_name")), clean_text(job.get("name")),
                       clean_labels(job.get("labels")), timing_runner, run_seconds, queue_seconds))
            if kind == "unknown" or executed:
                stored = self.db.one("SELECT kind, minutes, completed_at, labels FROM usage_jobs WHERE job_id=?", (job["id"],))
                this_month = stored["completed_at"] is None or stored["completed_at"] >= month_start(self.now())
                unidentified |= (kind == "unknown" and stored["kind"] == "unknown" and stored["minutes"] > 0
                                 and this_month
                                 and not (job.get("runner_name") and labels_settled(stored["labels"])))
                if executed and not stored["minutes"] and this_month:
                    self._uncertain.add(owner)  # its duration is unknown, so this scan cannot vouch for the total
        complete = run["status"] == "completed" and not unidentified and not incomplete
        if complete:
            if not all(job_finished(job) for job in jobs):
                raise GHError(0, "workflow attempt changed while collecting jobs")
            self.db.x("""INSERT INTO usage_runs(run_id,run_attempt,repo) VALUES(?,?,?)
                         ON CONFLICT(run_id,run_attempt) DO UPDATE SET repo=excluded.repo""",
                      (run["id"], run["run_attempt"], repo))
        return complete

    # --- reporting --------------------------------------------------------------
    def summary(self, owner, *, through=None, repos=None):
        """Monthly totals, optionally limited to an observation time and repository scope."""
        opts = settings(self.cfg)
        rates_usd = rates(opts)
        start = month_start(self.now() if through is None else through)
        conditions = "owner=? AND completed_at>=?"
        args = (owner, start)
        if through is not None:
            conditions += " AND completed_at<=?"
            args += (through,)
        if repos is not None:
            conditions += " AND repo IN (" + ",".join("?" for _ in repos) + ")"
            args += repos
        rows = self.db.q(f"""SELECT kind, SUM(minutes) AS minutes, COUNT(*) AS jobs FROM usage_jobs
                             WHERE {conditions} GROUP BY kind""", args)
        out = {"hosted_minutes": 0.0, "quota_minutes": 0.0, "hosted_usd": 0.0, "pool_minutes": 0,
               "pool_saved_usd": 0.0, "pool_jobs": 0, "hosted_jobs": 0, "unknown_minutes": 0}
        count_self_hosted = self.cfg.get("self_hosted_counts_against_quota", False)
        for row in rows:
            minutes = row["minutes"] or 0
            if row["kind"] in HOSTED_KINDS:
                out["hosted_minutes"] += minutes * ROUTER_WEIGHT[row["kind"]]
                out["hosted_usd"] += minutes * rates_usd[row["kind"]]
                out["hosted_jobs"] += row["jobs"]
            elif row["kind"] == "pool":
                # A pool job would otherwise have run on a standard Linux hosted runner (the workflow contract).
                out["pool_minutes"] += minutes
                out["pool_saved_usd"] += minutes * rates_usd["linux"]
                out["pool_jobs"] += row["jobs"]
            if row["kind"] == "unknown":
                out["unknown_minutes"] += minutes
            if count_self_hosted and row["kind"] in ("pool", "self_hosted"):
                out["quota_minutes"] += minutes
        out["quota_minutes"] += out["hosted_minutes"]
        out["hosted_usd"] = round(out["hosted_usd"], 2)
        out["pool_saved_usd"] = round(out["pool_saved_usd"], 2)
        return out

    # --- calibration ------------------------------------------------------------
    def calibrate(self, owner, exact, estimate, repos=None, *, observed_at=None):
        if exact is None or estimate is None or exact < float(settings(self.cfg)["min_calibration_minutes"]):
            return
        repositories = [list(item) for item in (self._scope(owner) if repos is None else repos)]
        now = self.now() if observed_at is None else observed_at
        count_self_hosted = bool(self.cfg.get("self_hosted_counts_against_quota", False))
        preweighted = not self.cfg.get("apply_sku_multipliers", True)
        self.db.x("""INSERT INTO usage_calibration(owner,month,exact,estimate,checked_at,repositories,
                                                   count_self_hosted,billing_preweighted)
                     VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(owner,month) DO UPDATE SET exact=excluded.exact,
                       estimate=excluded.estimate, checked_at=excluded.checked_at, repositories=excluded.repositories,
                       count_self_hosted=excluded.count_self_hosted, billing_preweighted=excluded.billing_preweighted
                     WHERE excluded.checked_at >= usage_calibration.checked_at""",
                  (owner, month_key(now), float(exact), float(estimate), now, json.dumps(repositories),
                   count_self_hosted, preweighted))

    def coverage(self, owner):
        """Share of billed usage the ledger saw at the latest exact reading, if recent and trustworthy.

        Returns None when there is no recent calibration or the ledger saw too little of the real usage
        or the repository scope or accounting settings have changed since calibration.
        """
        opts = settings(self.cfg)
        max_age = float(opts["calibration_max_age_days"]) * 86400
        row = self.db.one("""SELECT exact, estimate, repositories, count_self_hosted, billing_preweighted
                             FROM usage_calibration
                             WHERE owner=? AND checked_at>=? ORDER BY checked_at DESC LIMIT 1""",
                          (owner, self.now() - max_age))
        if (not row or not row["exact"] or row["estimate"] is None
                or row["repositories"] != json.dumps([list(item) for item in self._scope(owner)])
                or row["count_self_hosted"] != bool(self.cfg.get("self_hosted_counts_against_quota", False))
                or row["billing_preweighted"] != (not self.cfg.get("apply_sku_multipliers", True))):
            return None
        share = row["estimate"] / row["exact"]
        if share < float(opts["min_coverage"]) or share > MAX_COVERAGE:
            # Billing well below the ledger means it lagged or missed work, so it cannot vouch for the share.
            return None
        return min(1.0, share)

    def ever_calibrated(self, owner):
        return self.db.one("SELECT 1 AS x FROM usage_calibration WHERE owner=? LIMIT 1", (owner,)) is not None
