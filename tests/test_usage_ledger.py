"""SIMULATED: usage ledger, calibration and router fallback. Fake GitHub transport; nothing touches the network."""
from contextlib import closing
import datetime, json, os, sqlite3, sys, tempfile, unittest, urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_cipool import NOW, FakeGitHub, FakeShell, FakeTokens, add_machine, add_repo, make_engine
from cipool import usage
from cipool.db import DB
from cipool.engine import DEFAULTS, Engine
from cipool.github import GH
from cipool.github import ts
from cipool.server import apply_change
from cipool.setup_status import github_detail, integrations, onboarding

START = usage.month_start(NOW)


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class LedgerGitHub(FakeGitHub):
    """Emulates the time filter, filtered run cap and paginated job results."""

    def __init__(self):
        super().__init__()
        self.runs = {}
        self.all_jobs = {}
        self.fail_runs = set()
        self.run_errors = {}
        self.job_errors = {}
        self.job_totals = {}

    def __call__(self, method, url, headers, body):
        parsed = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        if path.endswith("/actions/runs") and "created" in query:
            self.calls.append((method, f"{path}?{parsed.query}"))
            repo = "/".join(path.split("/")[2:4])
            if repo in self.fail_runs:
                return 500, {}, b'{}'
            if repo in self.run_errors:
                status, headers = self.run_errors[repo]
                return status, headers, b'{}'
            start, end = map(ts, query["created"][0].split(".."))
            runs = [run for run in self.runs.get(repo, []) if start <= ts(run["created_at"]) <= end]
            return self.page(query, "workflow_runs", runs[:1000])
        if path.endswith("/jobs") and query.get("filter") == ["all"]:
            self.calls.append((method, f"{path}?{parsed.query}"))
            rid = int(path.split("/")[-2])
            page = int(query["page"][0])
            if (rid, page) in self.job_errors:
                return self.job_errors[rid, page], {}, b'{}'
            return self.page(query, "jobs", self.all_jobs.get(rid, []), self.job_totals.get(rid))
        return super().__call__(method, url, headers, body)

    @staticmethod
    def page(query, key, items, total=None):
        size = int(query["per_page"][0])
        start = (int(query["page"][0]) - 1) * size
        return 200, {}, json.dumps({
            key: items[start:start + size], "total_count": len(items) if total is None else total,
        }).encode()


def run(run_id, attempt=1, status="completed", created=START):
    return {"id": run_id, "run_attempt": attempt, "status": status, "created_at": iso(created)}


def job(jid, start, seconds, labels=("ubuntu-latest",), runner=None, attempt=1, status="completed"):
    return {"id": jid, "status": status, "labels": list(labels), "runner_name": runner, "run_attempt": attempt,
            "started_at": iso(start), "completed_at": iso(start + seconds) if status == "completed" else None}


def engine():
    e, db, _, _ = make_engine(live=False)
    gh = LedgerGitHub()
    e.gh.transport = gh
    e.router.gh = e.gh
    e.router.ledger.gh = e.gh
    return e, db, gh


class Pure(unittest.TestCase):
    def test_classify(self):
        fleet = ["self-hosted", "fleet"]
        self.assertEqual(usage.classify(["self-hosted", "fleet"], None, fleet), "pool")
        self.assertEqual(usage.classify(["self-hosted"], "cipool-box-12", fleet), "pool")
        self.assertEqual(usage.classify(["self-hosted", "gpu"], "other", fleet), "self_hosted")
        self.assertEqual(usage.classify(["macos-14"], None, fleet), "macos")
        self.assertEqual(usage.classify(["windows-latest"], None, fleet), "windows")
        self.assertEqual(usage.classify(["ubuntu-24.04-arm"], None, fleet), "linux_arm")
        self.assertEqual(usage.classify(["ubuntu-latest"], None, fleet), "linux")
        self.assertEqual(usage.classify([], None, fleet), "unknown")
        self.assertEqual(usage.classify(["gpu"], "custom-runner", fleet), "unknown")
        self.assertEqual(usage.classify(["ubuntu-slim"], None, fleet), "linux_slim")
        self.assertEqual(usage.classify(["windows-2025-vs2026"], None, fleet), "windows")
        self.assertEqual(usage.classify(["ubuntu-24.04-vs2026"], None, fleet), "unknown")
        # Every standard label GitHub documents for private repositories maps to a hosted kind.
        for label, kind in (("ubuntu-26.04", "linux"), ("ubuntu-26.04-arm", "linux_arm"),
                            ("windows-2025-vs2026", "windows"), ("windows-11-arm", "windows"),
                            ("windows-11-vs2026-arm", "windows"), ("macos-26-intel", "macos"),
                            ("macos-26", "macos"), ("xcode-27", "macos")):
            self.assertEqual(usage.classify([label], None, fleet), kind, label)
        self.assertEqual(usage.classify(["xcode"], None, fleet), "unknown")

    def test_slim_runner_has_its_own_rate_without_changing_pool_savings(self):
        e, db, _ = engine()
        self.addCleanup(db._mem.close)
        for jid, kind in ((1, "linux_slim"), (2, "pool")):
            db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at)
                    VALUES(?,1,1,'alice','alice/api',?,100,?)""", (jid, kind, START + 60))
        summary = e.router.ledger.summary("alice")
        self.assertEqual(summary["hosted_usd"], 0.2)
        self.assertEqual(summary["hosted_minutes"], 100)
        self.assertEqual(summary["pool_saved_usd"], 0.6)

    def test_billable_minutes_round_up_per_job(self):
        self.assertEqual(usage.billable_minutes(0, 10), 1)
        self.assertEqual(usage.billable_minutes(0, 60), 1)
        self.assertEqual(usage.billable_minutes(0, 61), 2)
        self.assertEqual(usage.billable_minutes(None, 60), 0)
        self.assertEqual(usage.billable_minutes(60, 30), 0)

    def test_effective_used(self):
        self.assertEqual(usage.effective_used(400, 0.8, 0.25), 500)
        self.assertEqual(usage.effective_used(400, None, 0.25), 500)
        self.assertEqual(usage.effective_used(400, None, 0), 400)

    def test_settings_merge_rates(self):
        s = usage.settings({"usage": {"rates_usd": {"linux": 0.008}, "uncalibrated_margin": 0.5}})
        self.assertEqual(s["rates_usd"]["linux"], 0.008)
        self.assertEqual(s["rates_usd"]["macos"], usage.DEFAULT_RATES["macos"])
        self.assertEqual(s["uncalibrated_margin"], 0.5)


class Sync(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.gh = engine()
        add_repo(self.db, "alice/api")
        add_repo(self.db, "alice/site", private=0)
        self.ledger = self.e.router.ledger

    def listing_windows(self):
        return [tuple(map(ts, urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["created"][0].split("..")))
                for _, path in self.gh.calls if "/alice/api/actions/runs?created=" in path]

    def test_a_job_that_completed_before_it_started_does_not_stop_the_ledger(self):
        """GitHub reported a finished job ending 57 minutes before it started; every later scan used to abort."""
        self.gh.runs["alice/api"] = [run(1), run(2)]
        bad = job(10, START + 3600, 60, runner="GitHub Actions 3")
        bad["completed_at"] = iso(START + 3600 - 57 * 60)
        bad["conclusion"] = "success"
        self.gh.all_jobs[1] = [bad, job(11, START + 7200, 90, runner="GitHub Actions 4")]
        self.gh.all_jobs[2] = [job(12, START + 9000, 30, runner="GitHub Actions 5")]

        self.assertIsNotNone(self.ledger.sync("alice"), "the scan completes")
        rows = {r["job_id"]: r for r in self.db.q("SELECT * FROM usage_jobs")}
        self.assertEqual(set(rows), {10, 11, 12})
        self.assertEqual((rows[10]["minutes"], rows[10]["run_seconds"], rows[10]["timing_runner"]), (0, None, ""))
        self.assertEqual((rows[11]["minutes"], rows[11]["run_seconds"]), (2, 90))
        self.assertEqual(self.ledger.summary("alice")["hosted_minutes"], 3)

    def test_a_finished_job_still_reported_in_progress_does_not_stop_the_ledger(self):
        """GitHub kept `in_progress` on jobs with a conclusion and an end time; every later scan used to restart."""
        self.gh.runs["alice/api"] = [run(1), run(2)]
        stale = job(10, START + 3600, 90, runner="GitHub Actions 3")
        stale.update(status="in_progress", conclusion="success")
        self.gh.all_jobs[1] = [stale, job(11, START + 7200, 60, runner="GitHub Actions 4")]
        self.gh.all_jobs[2] = [job(12, START + 9000, 30, runner="GitHub Actions 5")]

        self.assertIsNotNone(self.ledger.sync("alice"), "the scan completes")
        self.assertEqual(self.db.one("SELECT minutes FROM usage_jobs WHERE job_id=10")["minutes"], 2)
        self.assertEqual(self.ledger.summary("alice")["hosted_minutes"], 4)
        self.assertEqual({r["run_id"] for r in self.db.q("SELECT run_id FROM usage_runs WHERE repo='alice/api'")}, {1, 2})

    def test_a_job_rerunning_under_a_completed_run_still_restarts_the_scan(self):
        for conclusion, completed_at in ((None, None), ("success", None), (None, iso(START + 60))):
            with self.subTest(conclusion=conclusion, completed_at=completed_at):
                self.gh.runs["alice/api"] = [run(1)]
                active = job(10, START, 60, runner="GitHub Actions 3", status="in_progress")
                active.update(conclusion=conclusion, completed_at=completed_at)
                self.gh.all_jobs[1] = [active]

                self.assertIsNone(self.ledger.sync("alice"))
                self.assertIsNone(self.db.one("SELECT 1 FROM usage_runs WHERE run_id=1"))

    def test_a_finished_job_without_an_end_time_is_kept_and_collected_again(self):
        self.gh.runs["alice/api"] = [run(1)]
        open_end = job(20, START + 3600, 60, runner="GitHub Actions 3")
        open_end["completed_at"] = None
        open_end["conclusion"] = "success"
        self.gh.all_jobs[1] = [open_end, job(21, START + 7200, 60, runner="GitHub Actions 4")]

        self.assertIsNone(self.ledger.sync("alice"), "its minutes are not known yet")
        self.assertEqual({r["job_id"] for r in self.db.q("SELECT job_id FROM usage_jobs")}, {20, 21})
        open_end["completed_at"] = iso(START + 3600 + 150)
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.db.one("SELECT minutes FROM usage_jobs WHERE job_id=20")["minutes"], 3)

    def test_completed_old_window_is_reused_and_younger_rerun_is_found(self):
        history_start = START - usage.HISTORY_LOOKBACK
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        recent = run(2, created=NOW - 7 * usage.DAY)
        self.gh.runs["alice/api"] = [run(1, created=history_start), recent]
        self.gh.all_jobs[1] = [job(1, history_start, 60)]
        self.gh.all_jobs[2] = [job(2, NOW - usage.DAY, 60)]

        self.assertIsNotNone(self.ledger.sync("alice"))
        old, open_window = self.listing_windows()
        self.assertEqual(old[0], history_start)
        self.assertEqual(old[1] + 1, open_window[0])
        self.assertGreater(NOW - old[1], usage.HISTORY_LOOKBACK)

        recent["run_attempt"] = 2
        self.gh.all_jobs[2].append(job(3, NOW - 60, 60, attempt=2))
        restarted = usage.Ledger(self.db, self.ledger.gh, self.e.cfg, lambda: NOW)
        self.gh.calls.clear()
        self.assertIsNotNone(restarted.sync("alice"))
        self.assertEqual(self.listing_windows(), [open_window])
        self.assertEqual(restarted.summary("alice")["hosted_minutes"], 2)

        self.gh.calls.clear()
        restarted.now = lambda: NOW + usage.DAY
        self.assertIsNotNone(restarted.sync("alice"))
        self.assertEqual(self.listing_windows(), [
            (open_window[0], open_window[0] + usage.DAY - 1),
            (open_window[0] + usage.DAY, NOW + usage.DAY),
        ])

    def test_old_window_with_unfinished_run_is_checked_again(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        old = run(1, status="in_progress", created=START - usage.HISTORY_LOOKBACK)
        self.gh.runs["alice/api"] = [old]
        self.assertIsNotNone(self.ledger.sync("alice"))
        windows = self.listing_windows()
        self.assertEqual(len(windows), 2)

        old["status"] = "completed"
        self.gh.calls.clear()
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.listing_windows(), windows)

        self.gh.calls.clear()
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.listing_windows(), [windows[1]])

    def test_frozen_window_is_invalidated_by_scope_change_during_scan(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        self.assertIsNotNone(self.ledger.sync("alice"))
        windows = self.listing_windows()
        self.gh.calls.clear()

        def transport(method, url, headers, body):
            if "/alice/api/actions/runs?created=" in url:
                # Losing and regaining access can occur between two router scope reads.
                self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/api'")
                self.db.x("UPDATE repos SET accessible=1 WHERE full_name='alice/api'")
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        self.assertIsNone(self.ledger.sync("alice"))
        self.assertEqual(self.listing_windows(), [windows[1]])
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_frozen_history WHERE owner='alice'"))

        self.e.gh.transport = self.gh
        self.gh.calls.clear()
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.listing_windows(), windows)

    def test_month_rollover_discards_frozen_window(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        self.assertIsNotNone(self.ledger.sync("alice"))
        first = self.db.one("SELECT version FROM usage_frozen_history WHERE owner='alice'")
        following_month = usage.month_start(START + 32 * usage.DAY)
        self.ledger.now = lambda: following_month + 120
        self.gh.calls.clear()
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.listing_windows(), [(following_month - usage.HISTORY_LOOKBACK, following_month + 120)])
        record = self.db.one("SELECT month,version,windows FROM usage_frozen_history WHERE owner='alice'")
        self.assertEqual(record["month"], following_month)
        self.assertNotEqual(record["version"], first["version"])
        self.assertEqual(record["windows"], "{}")

    def test_invalid_frozen_window_is_discarded_and_rebuilt(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.db.x("UPDATE usage_frozen_history SET windows=? WHERE owner='alice'",
                  (json.dumps({"alice/api": "invalid"}),))
        self.gh.calls.clear()

        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.listing_windows(), [(START - usage.HISTORY_LOOKBACK, NOW)])
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_frozen_history WHERE owner='alice'"))

        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertIsNotNone(self.db.one("SELECT 1 FROM usage_frozen_history WHERE owner='alice'"))

    def seed(self):
        self.gh.runs["alice/api"] = [run(1, attempt=2, status="in_progress", created=START - 29 * 86400), run(2)]
        self.gh.runs["alice/site"] = [run(9)]
        self.gh.all_jobs[1] = [job(11, START + 100, 90, attempt=1), job(12, START + 400, 30, attempt=2),
                               job(13, START + 500, 600, status="in_progress")]
        self.gh.all_jobs[2] = [job(21, START + 900, 300, labels=("windows-latest",)),
                               job(22, START + 1000, 120, labels=("macos-14",)),
                               job(23, START + 1200, 600, labels=("self-hosted", "fleet"), runner="cipool-box-1"),
                               job(24, START - 7200, 600)]  # finished last month
        self.gh.all_jobs[9] = [job(91, START + 100, 6000)]

    def test_ingests_finished_jobs_in_private_repos_including_reruns(self):
        self.seed()
        self.assertTrue(self.ledger.sync("alice"))
        ids = {r["job_id"] for r in self.db.q("SELECT job_id FROM usage_jobs")}
        self.assertEqual(ids, {11, 12, 21, 22, 23, 24})  # no in-progress job, nothing from the public repo
        s = self.ledger.summary("alice")
        # linux 2 + 1 min, windows 5 min x2, macos 2 min x10 (router weights); last month excluded
        self.assertEqual(s["hosted_minutes"], 3 + 10 + 20)
        self.assertEqual(s["hosted_usd"], round(3 * 0.006 + 5 * 0.010 + 2 * 0.062, 2))
        self.assertEqual((s["pool_minutes"], s["pool_jobs"]), (10, 1))
        self.assertEqual(s["pool_saved_usd"], round(10 * 0.006, 2))

    def test_records_execution_and_queue_seconds_only_for_assigned_jobs(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [
            dict(job(10, START + 20, 49), runner_id=17, created_at=iso(START + 5),
                 name="lint", workflow_name="CI"),
            dict(job(11, START + 60, 13, labels=("example-arc",), runner="cipool-example-runner"),
                 runner_id=18, name="lint", workflow_name="CI"),
            dict(job(12, START + 72, 2), runner_id=0, created_at=iso(START + 71),
                 name="lint", workflow_name="CI", conclusion="failure"),
        ]
        self.assertIsNotNone(self.ledger.sync("alice"))
        rows = self.db.q("SELECT timing_runner, run_seconds, queue_seconds, minutes FROM usage_jobs ORDER BY job_id")
        self.assertEqual([tuple(row.values()) for row in rows],
                         [("hosted", 49, 15, 1), ("self_hosted", 13, None, 1), ("", None, None, 0)])
        rec, = self.e.recommendations()["recommendations"]
        self.assertEqual(rec["timing"]["hosted"]["run_p50_seconds"], 49)
        self.assertEqual(rec["timing"]["self_hosted"]["run_p50_seconds"], 13)
        self.assertEqual(rec["timing"]["self_hosted"]["queue_samples"], 0)

    def test_backfills_timing_once_for_existing_completed_attempt(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [dict(job(10, START + 20, 49, runner="Hosted Runner"), name="lint", workflow_name="CI")]
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.db.x("UPDATE usage_jobs SET timing_runner=NULL,run_seconds=NULL WHERE job_id=10")
        self.gh.calls.clear()
        for _ in range(2):
            self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(sum("filter=all" in path for _, path in self.gh.calls), 1)
        self.assertEqual(self.db.one("SELECT run_seconds FROM usage_jobs WHERE job_id=10")["run_seconds"], 49)

    def test_sync_is_incremental(self):
        self.seed()
        self.gh.runs["alice/api"][0]["status"] = "completed"
        self.gh.all_jobs[1].pop()  # only completed jobs remain
        self.assertIsNotNone(self.ledger.sync("alice"))
        before = len([c for c in self.gh.calls if "filter=all" in c[1]])
        self.assertIsNotNone(self.ledger.sync("alice"))
        after = len([c for c in self.gh.calls if "filter=all" in c[1]])
        self.assertEqual(before, after)
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM usage_jobs")["c"], 6)

    def test_new_attempt_of_a_seen_run_is_fetched_again(self):
        self.seed()
        old_run = self.gh.runs["alice/api"][0]
        old_run["status"] = "completed"
        self.gh.all_jobs[1].pop()
        self.assertTrue(self.ledger.sync("alice"))
        self.assertIsNotNone(self.db.one("SELECT 1 FROM usage_runs WHERE run_id=1 AND run_attempt=2"))
        old_run.update(run_attempt=3, status="in_progress")
        self.gh.all_jobs[1].append(job(14, START + 2000, 60, attempt=3))
        self.ledger.sync("alice")
        self.assertIsNotNone(self.db.one("SELECT 1 x FROM usage_jobs WHERE job_id=14"))

    def test_active_run_is_rechecked_for_newly_finished_jobs(self):
        self.seed()
        self.assertTrue(self.ledger.sync("alice"))
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_runs WHERE run_id=1"))
        self.gh.all_jobs[1][-1] = job(13, START + 500, 60, attempt=2)
        self.assertTrue(self.ledger.sync("alice"))
        self.assertIsNotNone(self.db.one("SELECT 1 FROM usage_jobs WHERE job_id=13"))

    def test_budget_resumes_at_the_next_page_and_repository(self):
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        add_repo(self.db, "alice/web", enabled=0)
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [job(i, START, 60) for i in range(1, 102)]
        for complete in (False, False, False, True):
            before = len(self.gh.calls)
            self.assertEqual(self.ledger.sync("alice") is not None, complete)
            self.assertEqual(len(self.gh.calls) - before, 1)
        calls = [path for _, path in self.gh.calls]
        self.assertIn("/alice/api/actions/runs?", calls[0])
        self.assertTrue(calls[1].endswith("&page=1"))
        self.assertTrue(calls[2].endswith("&page=2"))
        self.assertIn("/alice/web/actions/runs?", calls[3])
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 101)

    def test_resumed_scan_rechecks_new_runs_and_older_reruns_before_publishing(self):
        old_run = run(1, created=START - 7 * 86400)
        self.gh.runs["alice/api"] = [old_run]
        self.gh.all_jobs[1] = [job(1, START, 60)]
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        self.assertIsNone(self.ledger.sync("alice"))

        cutoff = int(NOW) + 3600
        self.ledger.now = lambda: cutoff
        old_run["run_attempt"] = 2
        self.gh.all_jobs[1].append(job(2, cutoff - 90, 60, attempt=2))
        self.gh.runs["alice/api"].append(run(2, created=cutoff - 60))
        self.gh.all_jobs[2] = [job(3, cutoff - 60, 59)]

        # A backfill page, a fresh run list, then two job pages.
        for _ in range(3):
            self.assertIsNone(self.ledger.sync("alice"))
        self.assertEqual(self.ledger.sync("alice").cutoff, cutoff)
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 3)

    def test_recheck_finishes_even_when_each_listing_takes_a_router_cycle(self):
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        add_repo(self.db, "alice/web", enabled=0)
        add_repo(self.db, "alice/tools", enabled=0)
        interval = self.e.cfg["router_interval_s"] + 1
        for index in range(5):
            self.ledger.now = lambda: NOW + index * interval
            self.assertIsNone(self.ledger.sync("alice"))
        self.ledger.now = lambda: NOW + 5 * interval
        result = self.ledger.sync("alice")
        self.assertEqual(result.cutoff, NOW + 2 * interval)
        self.assertEqual(len(self.gh.calls), 6)

    def test_filtered_run_cap_splits_at_an_exact_second(self):
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        start = int(START) - 65 * 86400
        middle = (start + int(NOW)) // 2
        self.gh.runs["alice/api"] = [run(i, created=middle + (i % 2)) for i in range(1, 1002)]
        for i in range(1, 1000):
            self.db.x("INSERT INTO usage_runs VALUES(?,1,'alice/api')", (i,))
        self.gh.all_jobs[1000] = [job(1000, START, 60)]
        self.gh.all_jobs[1001] = [job(1001, START, 60)]

        for cycles in range(1, 26):
            if self.ledger.sync("alice"):
                break
        else:
            self.fail("Partitioned scan did not finish")
        self.assertEqual(len(self.gh.calls), cycles)
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 2)

    def test_same_count_run_page_shift_is_rejected_and_retried(self):
        runs = [run(i) for i in range(1, 103)]
        self.gh.runs["alice/api"] = runs
        self.gh.all_jobs = {i: [job(i, START, 60)] for i in range(101, 104)}
        for run_id in range(2, 101):
            self.db.x("INSERT INTO usage_runs VALUES(?,1,'alice/api')", (run_id,))

        shifted = False

        def transport(method, url, headers, body):
            nonlocal shifted
            response = self.gh(method, url, headers, body)
            if not shifted and "actions/runs?created=" in url and url.endswith("&page=1"):
                runs.pop(0)
                runs.append(run(103))
                shifted = True
            return response

        self.e.gh.transport = transport
        self.assertIsNone(self.ledger.sync("alice"))
        self.assertTrue(shifted)
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertIsNotNone(self.db.one("SELECT 1 FROM usage_jobs WHERE job_id=101"))
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 3)

    def test_retry_cannot_erase_completed_job_observations(self):
        attempt = run(1)
        self.gh.runs["alice/api"] = [attempt]
        first = job(1, START, 300, labels=("self-hosted", "fleet"))
        self.gh.all_jobs[1] = [first]
        self.assertIsNotNone(self.ledger.sync("alice"))

        attempt["run_attempt"] = 2
        first.update(labels=[], started_at=None, completed_at=None)
        self.gh.all_jobs[1].append(job(2, START + 300, 60, attempt=2))
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.ledger.summary("alice")["pool_minutes"], 5)
        self.assertEqual(self.ledger.summary("alice")["hosted_minutes"], 1)

    def test_repo_rename_reassigns_jobs_without_recounting(self):
        add_repo(self.db, "alice/new-name", enabled=0)
        self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/new-name'")
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [job(1, START, 60)]
        self.assertIsNotNone(self.ledger.sync("alice"))

        self.db.x("UPDATE repos SET accessible=(full_name='alice/new-name') WHERE private=1")
        self.gh.runs["alice/new-name"] = self.gh.runs.pop("alice/api")
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 1)
        self.assertEqual(self.ledger.summary("alice", repos=("alice/new-name",))["hosted_jobs"], 1)
        self.assertEqual(self.db.one("SELECT repo FROM usage_runs WHERE run_id=1")["repo"], "alice/new-name")

    def test_repository_replaced_under_the_same_name_restarts_a_budgeted_scan(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        self.gh.runs["alice/api"] = [run(1, created=START - usage.HISTORY_LOOKBACK)]
        self.gh.all_jobs[1] = [job(11, START, 60)]
        one_request = lambda: usage.RequestBudget({"usage": {"max_requests_per_cycle": 1}})
        listings = lambda: len([p for _, p in self.gh.calls if p.startswith("/repos/alice/api/actions/runs?")])

        self.assertIsNone(self.ledger.sync("alice", one_request()))  # listed runs; job page still pending
        self.assertEqual(listings(), 1)
        self.db.x("UPDATE repos SET github_id=2 WHERE full_name='alice/api'")  # deleted and recreated
        self.gh.runs["alice/api"] = [run(2)]  # the replacement has its own history
        self.gh.all_jobs[2] = [job(21, START + 600, 120)]
        for _ in range(5):
            result = self.ledger.sync("alice", one_request())
            if result is not None:
                break
        self.assertIsNotNone(result)
        self.assertEqual(listings(), 3, "the replacement scans both older and younger ranges")
        self.assertFalse(any("/runs/1/jobs?" in path for _, path in self.gh.calls),
                         "the old repository's partial scan must not be resumed")
        self.assertEqual(result.scope, (("alice/api", 2),))
        self.assertEqual(self.ledger.summary("alice", repos=result.repos)["hosted_jobs"], 1)
        self.assertTrue(self.ledger.is_current("alice", result))
        self.db.x("UPDATE repos SET github_id=3 WHERE full_name='alice/api'")
        self.assertFalse(self.ledger.is_current("alice", result))

    def test_temporary_failure_retries_the_same_job_page(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [job(i, START, 60) for i in range(1, 102)]
        self.gh.job_errors[1, 2] = 500
        self.assertFalse(self.ledger.sync("alice"))
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_runs"))
        failed = self.gh.calls[-1]
        self.gh.job_errors.clear()
        before = len(self.gh.calls)
        self.assertTrue(self.ledger.sync("alice"))
        self.assertEqual(self.gh.calls[before:], [failed])
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 101)

    def test_incomplete_finished_job_is_retried_without_recounting_other_jobs(self):
        self.gh.runs["alice/api"] = [run(1)]
        unfinished = {**job(2, START, 60), "completed_at": None}
        self.gh.all_jobs[1] = [job(1, START, 60), unfinished]

        self.assertIsNone(self.ledger.sync("alice"))
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_runs"))
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 1)

        unfinished["completed_at"] = iso(START + 60)
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 2)

    def test_job_ids_keep_rerun_history_when_attempt_numbers_are_omitted(self):
        workflow = run(1)
        self.gh.runs["alice/api"] = [workflow]
        first = job(1, START, 60)
        first.pop("run_attempt")
        self.gh.all_jobs[1] = [first]
        self.assertIsNotNone(self.ledger.sync("alice"))

        workflow["run_attempt"] = 2
        second = job(2, START + 60, 120)
        second.pop("run_attempt")
        self.gh.all_jobs[1].append(second)
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.ledger.summary("alice")["hosted_minutes"], 3)
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 2)

    def test_slim_hosted_price_does_not_use_standard_linux_rate(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [job(1, START, 600, labels=("ubuntu-slim",))]
        self.assertIsNotNone(self.ledger.sync("alice"))
        summary = self.ledger.summary("alice")
        self.assertEqual(summary["hosted_minutes"], 10)
        self.assertEqual(summary["hosted_usd"], 0.02)

    def test_executed_job_without_start_time_is_collected_again(self):
        self.gh.runs["alice/api"] = [run(1)]
        missing = {**job(1, START, 300), "started_at": None, "conclusion": "success"}
        skipped = {**job(2, START, 0), "started_at": None, "conclusion": "skipped"}
        self.gh.all_jobs[1] = [missing, skipped]

        self.assertIsNone(self.ledger.sync("alice"), "a job with unknown minutes cannot certify the scan")
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_runs"))
        self.assertEqual(self.ledger.summary("alice")["hosted_minutes"], 0)

        missing["started_at"] = iso(START)
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertIsNotNone(self.db.one("SELECT 1 FROM usage_runs"))
        self.assertEqual(self.ledger.summary("alice")["hosted_minutes"], 5)

    def test_collector_restart_reuses_completed_attempts_from_sqlite(self):
        self.e.cfg["usage"] = {"max_requests_per_cycle": 2}
        self.gh.runs["alice/api"] = [run(1), run(2)]
        self.gh.all_jobs = {1: [job(1, START, 60)], 2: [job(2, START, 60)]}
        self.assertIsNone(self.ledger.sync("alice"))
        self.assertEqual(self.ledger.summary("alice")["hosted_jobs"], 1)

        self.gh.calls.clear()
        restarted = usage.Ledger(self.db, self.e.gh, self.e.cfg, self.ledger.now)
        self.assertIsNotNone(restarted.sync("alice"))
        self.assertEqual(restarted.summary("alice")["hosted_jobs"], 2)
        self.assertFalse(any("/runs/1/jobs" in path for _, path in self.gh.calls))

    def test_truncated_jobs_never_mark_the_run_complete(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [job(1, START, 60)]
        self.gh.job_totals[1] = 2
        self.assertFalse(self.ledger.sync("alice"))
        self.assertIsNone(self.db.one("SELECT 1 FROM usage_runs"))

    def test_only_confirmed_removal_excludes_repository(self):
        add_repo(self.db, "alice/removed", enabled=0)
        self.gh.run_errors["alice/removed"] = 403, {"Retry-After": "30"}
        self.assertFalse(self.ledger.sync("alice"))
        self.e.gh.backoff_until.clear()
        self.gh.run_errors["alice/removed"] = 404, {}
        self.assertFalse(self.ledger.sync("alice"))
        self.e.gh.list_repos = lambda owner: ([{
            "full_name": "alice/api", "owner": {"login": "alice"}, "name": "api", "private": True,
        }] if owner == "alice" else [])
        self.e.discover()
        self.assertEqual(self.db.one("SELECT accessible FROM repos WHERE full_name='alice/removed'")["accessible"], 0)
        self.assertTrue(self.ledger.sync("alice"))


class Calibration(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.gh = engine()
        self.ledger = self.e.router.ledger

    def test_requires_enough_minutes_and_coverage(self):
        self.ledger.calibrate("alice", 10, 10)
        self.assertIsNone(self.ledger.coverage("alice"))  # too small to trust
        self.ledger.calibrate("alice", 1000, 300)
        self.assertIsNone(self.ledger.coverage("alice"))  # ledger saw only 30%
        self.ledger.calibrate("alice", 1000, 800)
        self.assertEqual(self.ledger.coverage("alice"), 0.8)
        self.ledger.calibrate("alice", 1000, 1040)
        self.assertEqual(self.ledger.coverage("alice"), 1.0)  # rounding can put the ledger slightly ahead
        self.ledger.calibrate("alice", 1000, 1300)
        self.assertIsNone(self.ledger.coverage("alice"))  # billing that trails the ledger cannot vouch for it

    def test_legacy_unscoped_calibration_is_ineligible(self):
        self.db.x("""INSERT INTO usage_calibration(owner,month,exact,estimate,checked_at)
                     VALUES('alice',?,1200,1200,?)""", (usage.month_key(NOW), NOW))
        self.assertIsNone(self.ledger.coverage("alice"))

    def test_calibration_expires(self):
        self.ledger.calibrate("alice", 1000, 900)
        self.e.router.now = self.ledger.now = lambda: NOW + 50 * 86400
        self.assertIsNone(self.ledger.coverage("alice"))
        self.assertTrue(self.ledger.ever_calibrated("alice"))


class RouterFallback(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.gh = engine()
        add_repo(self.db, "alice/api")
        self.db.x("DELETE FROM owners WHERE login='bob'")
        # 1,900 hosted Linux minutes this month, all visible to the ledger.
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [job(100 + i, START + i * 4000, 3800) for i in range(30)]
        self.gh.usage["alice"] = {"usageItems": [{"product": "actions", "sku": "linux", "quantity": 1900}]}

    def owner(self):
        return self.db.one("SELECT * FROM owners WHERE login='alice'")

    def test_lagging_billing_cannot_calibrate_a_hosted_fallback(self):
        # Real use 1,900; the ledger sees 950 (half); billing lags at 475.
        self.gh.all_jobs[1] = [job(100 + i, START + i * 4000, 3800) for i in range(15)]  # 960 minutes
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 475
        self.e.router.run()
        self.assertIsNone(self.owner()["coverage"])

        self.gh.fail_usage.add("alice")
        self.gh.vars["alice/api"] = '["self-hosted","fleet"]'
        self.db.x("UPDATE owners SET last_target='fleet' WHERE login='alice'")
        decision = self.e.router.run(apply=True)[0]
        self.assertIsNone(decision["used"])
        self.assertEqual(decision["applied"], 0)
        self.assertEqual(self.gh.vars["alice/api"], '["self-hosted","fleet"]')

    def test_exact_reading_calibrates_the_ledger(self):
        row = self.e.router.run()[0]
        self.assertEqual(row["used"], 1900)
        o = self.owner()
        self.assertEqual(o["usage_source"], "exact")
        self.assertEqual(o["estimate_used"], 1920)
        self.assertEqual(o["coverage"], 1.0)

    def test_calibration_excludes_jobs_finished_after_the_billing_read(self):
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 200
        self.gh.all_jobs[1] = [job(100, NOW - 6000, 6000), job(101, NOW, 6000)]

        def transport(method, url, headers, body):
            response = self.gh(method, url, headers, body)
            if "/settings/billing/usage" in url:
                self.e.router.now = self.e.router.ledger.now = lambda: NOW + 6000
            return response

        self.e.gh.transport = transport
        self.e.router.run()
        self.assertEqual(self.owner()["estimate_used"], 200)
        self.assertEqual(self.owner()["coverage"], 0.5)

    def finish_late_scan(self, allowance_minutes):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate",
                                       "allowance_minutes": allowance_minutes})
        add_repo(self.db, "alice/web", enabled=0)
        add_repo(self.db, "alice/tools", enabled=0)
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        interval = self.e.cfg["router_interval_s"] + 1

        for index in range(8):  # Two scans, each with three listing requests and one or zero job requests.
            self.e.router.now = self.e.router.ledger.now = lambda: NOW + index * interval
            decision = self.e.router.run(apply=True)[0]
            cutoff = self.owner()["ledger_synced_at"]
            if cutoff is not None:
                self.assertLess(cutoff, self.e.router.now() - interval)
                return decision
            self.assertEqual(decision["applied"], 0)
        self.fail("The catch-up scan did not finish")

    def test_stale_scan_cannot_make_a_hosted_routing_change(self):
        self.gh.vars["alice/api"] = '["self-hosted","fleet"]'
        decision = self.finish_late_scan(4000)
        self.assertIsNone(decision["used"])
        self.assertEqual(decision["applied"], 0)
        self.assertEqual(self.gh.vars["alice/api"], '["self-hosted","fleet"]')

    def keep_pool_online(self):
        add_machine(self.db, "box")
        self.db.x("UPDATE machines SET probe_checked_at=? WHERE name='box'", (NOW + 86400,))  # online every cycle

    def test_stale_scan_can_move_to_pool_on_observed_usage(self):
        self.keep_pool_online()
        self.gh.vars["alice/api"] = '"ubuntu-latest"'
        decision = self.finish_late_scan(1900)
        self.assertEqual((decision["used"], decision["target"], decision["applied"]), (1920, "fleet", 1))

    def test_stale_scan_with_exhausted_allowance_does_not_send_jobs_to_an_offline_pool(self):
        self.assertFalse(self.e.router.pool_online())
        self.gh.vars["alice/api"] = '"ubuntu-latest"'
        decision = self.finish_late_scan(1900)
        self.assertEqual(decision["applied"], 0)
        self.assertEqual(self.gh.vars["alice/api"], '"ubuntu-latest"')

    def test_long_scan_calibrates_against_an_exact_read_from_an_earlier_cycle(self):
        add_repo(self.db, "alice/web", enabled=0)
        add_repo(self.db, "alice/tools", enabled=0)
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        interval = self.e.cfg["router_interval_s"] + 1
        for index in range(7):
            self.e.router.now = self.e.router.ledger.now = lambda: NOW + index * interval
            self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)
        row = self.db.one("SELECT checked_at FROM usage_calibration WHERE owner='alice'")
        self.assertEqual(row["checked_at"], NOW + 3 * interval)
        self.assertEqual(self.owner()["ledger_synced_at"], row["checked_at"])

    def test_billing_read_before_a_repository_replacement_cannot_calibrate_the_new_scope(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                e, db, gh = engine()
                self.addCleanup(db._mem.close)
                add_repo(db, "alice/api")
                for name in ("alice/web", "alice/tools"):
                    add_repo(db, name, enabled=0)
                db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
                db.x("DELETE FROM owners WHERE login='bob'")
                gh.runs["alice/api"] = self.gh.runs["alice/api"]
                gh.all_jobs[1] = self.gh.all_jobs[1]
                gh.usage["alice"] = self.gh.usage["alice"]
                e.cfg["usage"] = {"max_requests_per_cycle": 1}
                interval = e.cfg["router_interval_s"] + 1
                for index in range(10):
                    e.router.now = e.router.ledger.now = lambda: NOW + index * interval
                    e.router.run()
                    if index == 0:
                        gh.fail_usage.add("alice")  # only the first cycle reads billing
                        if replace:
                            db.x("UPDATE repos SET github_id=2 WHERE full_name='alice/api'")
                coverage = e.router.ledger.coverage("alice")
                if replace:
                    self.assertIsNone(coverage, "the old repository's reading must not vouch for its replacement")
                else:
                    self.assertEqual(coverage, 1.0)

    def test_billing_read_during_a_repository_replacement_cannot_calibrate_the_new_scope(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                e, db, gh = engine()
                self.addCleanup(db._mem.close)
                add_repo(db, "alice/api")
                db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
                db.x("DELETE FROM owners WHERE login='bob'")
                gh.runs["alice/api"] = self.gh.runs["alice/api"]
                gh.all_jobs[1] = self.gh.all_jobs[1]
                gh.usage["alice"] = self.gh.usage["alice"]

                def transport(method, url, headers, body):
                    if replace and "/settings/billing/usage" in url:
                        # Discovery binds a recreated repository while GitHub computes the billing response.
                        db.x("UPDATE repos SET github_id=2 WHERE full_name='alice/api'")
                    return gh(method, url, headers, body)
                e.gh.transport = transport
                row = e.router.run()[0]
                self.assertEqual(row["used"], 1900, "the reading still routes")
                coverage = e.router.ledger.coverage("alice")
                if replace:
                    self.assertIsNone(coverage, "a reading that straddles the change must not vouch for the new scope")
                else:
                    self.assertEqual(coverage, 1.0)

    def test_long_scan_can_calibrate_when_first_sample_is_below_minimum(self):
        add_repo(self.db, "alice/web", enabled=0)
        add_repo(self.db, "alice/tools", enabled=0)
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        interval = self.e.cfg["router_interval_s"] + 1
        self.gh.all_jobs[1] = [job(101, NOW - 6000, 6000)]
        for index in range(7):
            self.e.router.now = self.e.router.ledger.now = lambda: NOW + index * interval
            self.gh.usage["alice"]["usageItems"][0]["quantity"] = 10 if index == 0 else 200
            self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 0.5)

    def test_billing_rejects_action_items_in_a_different_month(self):
        self.gh.usage["alice"]["usageItems"][0]["date"] = iso(START - 86400)[:10]
        row = self.e.router.run(apply=True)[0]
        self.assertIsNone(row["used"])
        self.assertEqual(self.gh.vars, {})

    def test_estimate_holds_at_unknown_runner_but_savings_still_collect(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        custom = job(401, START, 60 * 10, labels=(), runner="custom-runner")
        self.gh.all_jobs[1] = [custom, job(402, START, 60, labels=("self-hosted", "fleet"))]
        self.assertIsNone(self.e.router.run(apply=True)[0]["used"])
        self.assertEqual(self.gh.vars, {})
        self.assertEqual(self.owner()["pool_minutes"], 1)

        custom["labels"].append("self-hosted")
        self.assertEqual(self.e.router.run(apply=True)[0]["used"], 0)
        self.assertIn("alice/api", self.gh.vars)
        self.assertEqual(self.owner()["pool_minutes"], 1)

    def test_estimate_revisits_legacy_unknown_jobs_in_frozen_history(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.db.x("UPDATE repos SET github_id=501 WHERE full_name='alice/api'")
        created = START - usage.HISTORY_LOOKBACK
        self.gh.runs["alice/api"] = [run(1, created=created)]
        reported = dict(job(401, START, 60, labels=(), runner="example-runner"), runner_id=17)
        self.gh.all_jobs[1] = [reported]
        # Mimic a legacy collector that marked the attempt and creation window complete.
        self.db.x("INSERT INTO usage_runs VALUES(1,1,'alice/api')")
        self.db.x("""INSERT INTO usage_frozen_history(owner,month,scan_cutoff,windows)
                     VALUES('alice',?,?,?)""", (START, NOW, json.dumps({"alice/api": int(created + usage.DAY - 1)})))
        self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,
                                            workflow,timing_runner,run_seconds)
                     VALUES(401,1,1,'alice','alice/api','unknown',1,?,'CI','unknown',60)""", (START + 60,))

        self.assertIsNone(self.e.router.run()[0]["used"])
        self.assertIsNone(self.owner()["ledger_synced_at"])
        reported["labels"] = ["ubuntu-latest"]
        self.e.router.run()
        self.assertEqual(self.owner()["ledger_synced_at"], NOW)
        self.assertEqual(self.e.router.ledger.summary("alice")["quota_minutes"], 1)
        self.assertEqual(self.db.one("SELECT timing_runner FROM usage_jobs WHERE job_id=401")["timing_runner"], "hosted")
        self.gh.calls.clear()
        self.e.router.run()
        self.assertFalse(any("/jobs?" in path for _, path in self.gh.calls))

    def test_unknown_runner_with_stored_labels_is_fetched_once(self):
        self.gh.all_jobs[1] = [dict(job(401, START, 60 * 10, labels=("scale-set",), runner="custom-runner"), runner_id=17)]
        ledger = self.e.router.ledger
        self.assertIsNotNone(ledger.sync("alice"))
        self.assertEqual(ledger.summary("alice")["unknown_minutes"], 10)
        self.gh.calls.clear()
        self.assertIsNotNone(ledger.sync("alice"))
        self.assertFalse(any("/jobs?" in path for _, path in self.gh.calls), self.gh.calls)
        self.assertEqual(ledger.summary("alice")["unknown_minutes"], 10, "still unknown, so estimates still hold")

        # A later release or setting that recognizes the labels applies to the stored job without a fetch.
        ledger.cfg["fleet_labels"] = ["scale-set"]
        ledger.sync("alice")
        self.assertFalse(any("/jobs?" in path for _, path in self.gh.calls), self.gh.calls)
        self.assertEqual((ledger.summary("alice")["unknown_minutes"], ledger.summary("alice")["pool_minutes"]), (0, 10))
        self.assertEqual(self.db.one("SELECT timing_runner FROM usage_jobs WHERE job_id=401")["timing_runner"], "self_hosted")

    def test_unknown_job_without_a_runner_name_is_fetched_again(self):
        # A pool runner can be recognized by its name alone, so labels settle nothing until the name is known.
        reported = dict(job(401, START, 60, labels=("scale-set",)), runner_id=17)
        self.gh.all_jobs[1] = [reported]
        ledger = self.e.router.ledger
        ledger.sync("alice")
        self.assertEqual(ledger.summary("alice")["unknown_minutes"], 1)
        reported["runner_name"] = "cipool-box-1"
        ledger.sync("alice")
        self.assertEqual(ledger.summary("alice")["pool_minutes"], 1)

    def test_a_capped_label_is_not_matched_locally(self):
        self.gh.all_jobs[1] = [job(401, START, 60, labels=["x" * 101], runner="custom-runner")]
        ledger = self.e.router.ledger
        ledger.cfg["fleet_labels"] = ["x" * 100]
        for _ in range(2):
            ledger.sync("alice")
            self.assertEqual((ledger.summary("alice")["unknown_minutes"], ledger.summary("alice")["pool_minutes"]), (1, 0))

    def test_capped_labels_are_fetched_again(self):
        # The stored copy keeps 20 labels of 100 characters, so it may lack the one that identifies the runner.
        for labels, fleet in (([f"custom-{i:02d}" for i in range(21)], "custom-20"), (["x" * 101], "x" * 101)):
            with self.subTest(fleet=fleet[:10]):
                e, db, gh = engine()
                add_repo(db, "alice/api")
                gh.runs["alice/api"] = [run(1)]
                gh.all_jobs[1] = [job(401, START, 60, labels=labels, runner="custom-runner")]
                ledger = e.router.ledger
                ledger.sync("alice")
                self.assertEqual(ledger.summary("alice")["unknown_minutes"], 1)
                ledger.cfg["fleet_labels"] = [fleet]
                ledger.sync("alice")
                self.assertEqual(ledger.summary("alice")["pool_minutes"], 1)

    def test_recent_unknown_job_does_not_discard_frozen_history(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.db.x("UPDATE repos SET github_id=501 WHERE full_name='alice/api'")
        created = START - usage.HISTORY_LOOKBACK
        frozen_through = int(created + usage.DAY - 1)
        self.gh.runs["alice/api"] = [run(1, created=created)]
        self.db.x("INSERT INTO usage_runs VALUES(1,1,'alice/api')")
        self.db.x("""INSERT INTO usage_frozen_history(owner,month,scan_cutoff,windows)
                     VALUES('alice',?,?,?)""",
                  (START, NOW, json.dumps({"alice/api": frozen_through})))
        version = self.db.one("SELECT version FROM usage_frozen_history WHERE owner='alice'")["version"]
        marker = {"version": version, "month": START,
                  "windows": {"alice/api": frozen_through}, "repos": ["alice/api"]}
        self.db.x("UPDATE usage_frozen_history SET unknown_rechecked=? WHERE owner='alice'", (json.dumps(marker),))
        self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,
                                            workflow,timing_runner,run_seconds)
                     VALUES(402,2,1,'alice','alice/api','unknown',1,?,'CI','unknown',60)""", (START + 60,))

        self.gh.calls.clear()
        self.e.router.run()
        self.gh.calls.clear()
        self.e.router.run()
        windows = [urllib.parse.unquote(path) for _, path in self.gh.calls if "/actions/runs?created=" in path]
        self.assertTrue(windows)
        self.assertFalse(any(f"created={usage._iso(created)}.." in path for path in windows), windows)

    def test_legacy_unknown_history_rechecks_each_repository_once(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        add_repo(self.db, "alice/site")
        self.db.x("UPDATE repos SET github_id=501 WHERE full_name='alice/api'")
        self.db.x("UPDATE repos SET github_id=502 WHERE full_name='alice/site'")
        created = START - usage.HISTORY_LOOKBACK
        frozen_through = int(created + usage.DAY - 1)
        windows = {"alice/api": frozen_through, "alice/site": frozen_through}
        for run_id, repo, job_id in ((1, "alice/api", 411), (2, "alice/site", 412)):
            self.gh.runs[repo] = [run(run_id, created=created)]
            self.db.x("INSERT INTO usage_runs VALUES(1,1,?)" if run_id == 1 else
                       "INSERT INTO usage_runs VALUES(2,1,?)", (repo,))
            self.gh.all_jobs[run_id] = [dict(job(job_id, START, 60, labels=("hosted",)), runner_id=17)]
            self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,
                                                workflow,timing_runner,run_seconds)
                         VALUES(?,?,1,'alice',?,'unknown',1,?,'CI','unknown',60)""",
                      (job_id, run_id, repo, START + 60))
        self.db.x("""INSERT INTO usage_frozen_history(owner,month,scan_cutoff,windows)
                     VALUES('alice',?,?,?)""", (START, NOW, json.dumps(windows)))

        self.e.router.run()

        job_paths = [path for _, path in self.gh.calls if "/jobs?filter=all" in path]
        self.assertTrue(any("/runs/1/jobs?" in path for path in job_paths), job_paths)
        self.assertTrue(any("/runs/2/jobs?" in path for path in job_paths), job_paths)

    def test_recheck_marker_must_match_month_and_version(self):
        ledger = self.e.router.ledger
        start = int(START) - usage.HISTORY_LOOKBACK
        for version, month in (("old", START), ("current", START - 31 * usage.DAY)):
            marker = usage.FrozenHistory(version, {}, {"alice/api"}).marker(month)
            self.db.x("""INSERT OR REPLACE INTO usage_frozen_history(owner,month,version,unknown_rechecked)
                         VALUES('alice',?,'current',?)""", (START, marker))
            self.assertFalse(ledger._load_frozen("alice", START, NOW, start, NOW).unknown_rechecked)

    def test_rollback_refreeze_invalidates_unknown_recheck_marker(self):
        self.db.x("UPDATE repos SET github_id=501 WHERE full_name='alice/api'")
        created = START - usage.HISTORY_LOOKBACK
        windows = json.dumps({"alice/api": int(created + usage.DAY - 1)})
        self.gh.runs["alice/api"] = [run(1, created=created)]
        self.gh.all_jobs[1] = [job(401, START, 60, labels=("ubuntu-latest",))]
        self.db.x("INSERT INTO usage_runs VALUES(1,1,'alice/api')")
        self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at)
                     VALUES(401,1,1,'alice','alice/api','unknown',1,?)""", (START + 60,))
        self.db.x("""INSERT INTO usage_frozen_history(owner,month,scan_cutoff,windows)
                     VALUES('alice',?,?,?)""", (START, NOW, windows))
        ledger = self.e.router.ledger
        # Interrupt after invalidating the old window, before the first GitHub request.
        budget = usage.RequestBudget(ledger.cfg)
        budget.remaining = 0
        ledger.sync("alice", budget)
        row = self.db.one("SELECT * FROM usage_frozen_history WHERE owner='alice'")
        self.assertEqual(json.loads(row["windows"]), {})
        self.assertEqual(json.loads(row["unknown_rechecked"])["repos"], ["alice/api"])
        # A previous release rebuilds the window without fetching the recorded attempt.
        self.db.x("UPDATE usage_frozen_history SET windows=? WHERE owner='alice'", (windows,))
        restarted = usage.Ledger(self.db, ledger.gh, ledger.cfg, ledger.now)
        restarted.sync("alice")
        self.assertEqual(self.db.one("SELECT kind FROM usage_jobs WHERE job_id=401")["kind"], "linux")

    def finish_jobs_after_cutoff(self):
        def transport(method, url, headers, body):
            if "/actions/runs/1/jobs" in url:
                self.e.router.now = self.e.router.ledger.now = lambda: NOW + 60
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport

    def test_unidentified_job_after_cutoff_blocks_estimated_routing(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.gh.all_jobs[1] = [job(1, NOW, 60, labels=("custom-gpu",), runner="unidentified")]
        self.finish_jobs_after_cutoff()

        decision = self.e.router.run(apply=True)[0]
        self.assertEqual(self.e.router.now(), NOW + 60)
        self.assertEqual(self.e.router.ledger.summary("alice")["unknown_minutes"], 1)
        self.assertIsNone(decision["used"])
        self.assertFalse(self.gh.vars)

    def test_calibrated_estimate_includes_jobs_observed_after_cutoff(self):
        self.db.x("UPDATE owners SET allowance_minutes=240 WHERE login='alice'")
        self.e.router.ledger.calibrate("alice", 200, 100)
        self.gh.fail_usage.add("alice")
        self.gh.all_jobs[1] = [job(1, NOW - 6000, 6000), job(2, NOW - 2940, 3000)]
        self.finish_jobs_after_cutoff()

        decision = self.e.router.run(apply=True)[0]
        self.assertEqual(self.owner()["ledger_synced_at"], NOW)
        self.assertEqual((decision["used"], decision["target"], decision["applied"]), (250, "fleet", 1))

    def test_usage_mode_change_during_variable_read_rejects_previous_exact_target(self):
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 10
        self.gh.vars["alice/api"] = '["self-hosted","fleet"]'

        def transport(method, url, headers, body):
            if method == "GET" and "/actions/variables" in url:
                apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        decision = self.e.router.run(apply=True)[0]
        self.assertEqual(self.owner()["usage_mode"], "estimate")
        self.assertEqual((decision["target"], decision["applied"]), ("hosted", 0))
        self.assertEqual(self.gh.vars["alice/api"], '["self-hosted","fleet"]')

    def test_estimate_expiring_during_variable_read_cannot_write_hosted(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate", "allowance_minutes": 4000})
        self.gh.vars["alice/api"] = '["self-hosted","fleet"]'
        reads = []

        def transport(method, url, headers, body):
            if method == "GET" and "/actions/variables" in url:
                reads.append(url)
                self.e.router.now = self.e.router.ledger.now = lambda: NOW + self.e.cfg["router_interval_s"] + 1
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        decision = self.e.router.run(apply=True)[0]
        self.assertTrue(reads)
        self.assertEqual(decision["applied"], 0)
        self.assertEqual(self.gh.vars["alice/api"], '["self-hosted","fleet"]')

    def test_billing_response_after_month_rollover_cannot_write_old_target(self):
        period_end = usage.month_start(NOW + 32 * 86400)
        self.e.router.now = self.e.router.ledger.now = lambda: period_end - 1
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 2100

        def transport(method, url, headers, body):
            response = self.gh(method, url, headers, body)
            if "/settings/billing/usage" in url:
                self.e.router.now = self.e.router.ledger.now = lambda: period_end + 1
            return response

        self.e.gh.transport = transport
        decision = self.e.router.run(apply=True)[0]
        self.assertTrue(any("/settings/billing/usage" in path for _, path in self.gh.calls))
        self.assertGreater(self.e.router.now(), period_end)
        self.assertIsNone(decision["used"])
        self.assertEqual(decision["applied"], 0)

    def test_revoked_admission_during_variable_read_blocks_the_write(self):
        for statement in (
            None,
            "UPDATE owners SET enabled=0 WHERE login='alice'",
            "UPDATE repos SET enabled=0 WHERE full_name='alice/api'",
            "UPDATE repos SET workflow_verified=0 WHERE full_name='alice/api'",
            "UPDATE repos SET accessible=0 WHERE full_name='alice/api'",
        ):
            with self.subTest(revocation=statement):
                e, db, gh = engine()
                self.addCleanup(db._mem.close)
                add_repo(db, "alice/api")
                gh.usage["alice"] = self.gh.usage["alice"]
                reads = []

                def transport(method, url, headers, body):
                    if method == "GET" and "/actions/variables" in url:
                        reads.append(url)
                        if statement:
                            db.x(statement)
                    return gh(method, url, headers, body)

                e.gh.transport = transport
                e.router.run(apply=True)
                self.assertTrue(reads)
                self.assertEqual("alice/api" in gh.vars, statement is None)

    def test_rollover_during_variable_read_blocks_the_write(self):
        period_end = usage.month_start(NOW + 32 * 86400)
        self.e.router.now = self.e.router.ledger.now = lambda: period_end - 1
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 2100

        def transport(method, url, headers, body):
            if method == "GET" and "/actions/variables" in url:
                self.e.router.now = self.e.router.ledger.now = lambda: period_end + 1
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        self.e.router.run(apply=True)
        self.assertGreaterEqual(self.e.router.now(), period_end)
        self.assertEqual(self.gh.vars, {})

    def exhausted_reading_at_month_end(self, rollover):
        """Bill 2,100 of 2,000 minutes with no pool online; optionally cross into the next month right after."""
        period_end = usage.month_start(NOW + 32 * 86400)
        self.e.router.now = self.e.router.ledger.now = lambda: period_end - 1
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 2100
        accepted = self.e.router._usage_alert

        def billing_accepted(login, message, apply):
            accepted(login, message, apply)
            if rollover:
                self.e.router.now = self.e.router.ledger.now = lambda: period_end + 1

        self.e.router._usage_alert = billing_accepted
        decision = self.e.router.run(apply=True)[0]
        self.assertTrue(any("/settings/billing/usage" in path for _, path in self.gh.calls))
        open_alert = self.db.one("SELECT 1 FROM alerts WHERE kind='fleet-offline' AND key='alice' AND resolved_at IS NULL")
        return decision, open_alert is not None

    def test_month_ending_after_billing_is_accepted_does_not_publish_old_usage(self):
        decision, alerted = self.exhausted_reading_at_month_end(rollover=True)
        self.assertGreater(self.e.router.now(), usage.month_start(NOW + 32 * 86400))
        owner = self.owner()
        self.assertEqual((owner["used"], owner["remaining"], owner["usage_source"]), (None, None, ""))
        self.assertEqual((decision["used"], decision["applied"]), (None, 0))
        self.assertFalse(alerted, "last month's balance must not raise fleet-offline in the new month")
        self.assertEqual(self.gh.vars, {})

    def test_billing_in_the_same_month_still_publishes_usage_and_alerts(self):
        decision, alerted = self.exhausted_reading_at_month_end(rollover=False)
        owner = self.owner()
        self.assertEqual((owner["used"], owner["remaining"], owner["usage_source"]), (2100, -100, "exact"))
        self.assertEqual((decision["target"], decision["applied"]), ("fleet", 1))
        self.assertTrue(alerted)

    def late_scan_with_pool(self, expire_pool_during_read):
        self.keep_pool_online()
        self.assertTrue(self.e.router.pool_online())
        self.gh.vars["alice/api"] = '"ubuntu-latest"'
        reads = []

        def transport(method, url, headers, body):
            if method == "GET" and "/actions/variables" in url:
                reads.append(url)
                if expire_pool_during_read:
                    self.db.x("UPDATE machines SET probe_checked_at=0")
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        # 1,920 known minutes leave 180 of 2,100, inside the 200-minute reserve: pool only while it is online.
        decision = self.finish_late_scan(2100)
        self.assertTrue(reads)
        return decision

    def test_pool_going_offline_during_read_blocks_a_stale_fleet_write(self):
        decision = self.late_scan_with_pool(expire_pool_during_read=True)
        self.assertFalse(self.e.router.pool_online())
        self.assertEqual((decision["target"], decision["applied"]), ("fleet", 0))
        self.assertEqual(self.gh.vars["alice/api"], '"ubuntu-latest"')
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/api'")["ci_runner"], "")

    def test_stale_fleet_write_proceeds_while_the_pool_stays_online(self):
        decision = self.late_scan_with_pool(expire_pool_during_read=False)
        self.assertEqual((decision["target"], decision["applied"]), ("fleet", 1))
        self.assertEqual(json.loads(self.gh.vars["alice/api"]), ["self-hosted", "fleet"])

    def estimated_write_while(self, change):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/api'")
        self.gh.repos["alice/api"] = {"id": 1}  # the live repository is the one cipool bound
        reads = []

        def transport(method, url, headers, body):
            if method == "GET" and "/actions/variables" in url:
                reads.append(url)
                change()
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        decision = self.e.router.run(apply=True)[0]
        self.assertTrue(reads)
        return decision

    def rediscover_api(self, github_id, created=START - 86400):
        self.e.gh.list_repos = lambda _: [{"id": github_id, "full_name": "alice/api", "owner": {"login": "alice"},
                                           "name": "api", "private": True,
                                           "created_at": iso(created) if isinstance(created, (int, float)) else created}]
        self.e.discover()

    def test_same_repository_rediscovered_during_read_still_writes(self):
        decision = self.estimated_write_while(lambda: self.rediscover_api(1))
        self.assertEqual((decision["target"], decision["applied"]), ("fleet", 1))
        self.assertIn("alice/api", self.gh.vars)

    def test_repository_id_changing_during_read_blocks_the_estimated_write(self):
        decision = self.estimated_write_while(
            lambda: self.db.x("UPDATE repos SET github_id=2 WHERE full_name='alice/api'"))
        self.assertEqual(decision["applied"], 0)
        self.assertEqual(self.gh.vars, {})

    def test_replacement_repository_found_during_read_loses_admission(self):
        decision = self.estimated_write_while(lambda: self.rediscover_api(2))
        self.assertEqual(decision["applied"], 0)
        self.assertEqual(self.gh.vars, {})
        repo = self.db.one("SELECT * FROM repos WHERE full_name='alice/api'")
        self.assertEqual((repo["github_id"], repo["enabled"], repo["workflow_verified"], repo["ci_runner"]),
                         (2, 0, 0, ""))

    def admission(self):
        row = self.db.one("SELECT * FROM repos WHERE full_name='alice/api'")
        return tuple(row[k] for k in ("github_id", "enabled", "workflow_verified", "ci_runner"))

    def legacy_row(self, last_seen):
        self.db.x("UPDATE repos SET ci_runner='\"ubuntu-latest\"', last_seen=? WHERE full_name='alice/api'",
                  (last_seen,))
        self.assertIsNone(self.admission()[0])

    def test_rows_stored_before_repository_ids_adopt_the_id_without_losing_admission(self):
        self.legacy_row(NOW - 600)
        admission = self.admission
        self.rediscover_api(7)
        self.assertEqual(admission(), (7, 1, 1, '"ubuntu-latest"'))
        self.rediscover_api(None)  # a listing without an id keeps the stored identity
        self.assertEqual(admission(), (7, 1, 1, '"ubuntu-latest"'))
        self.rediscover_api(True)  # a non-integer id is not an identity
        self.assertEqual(admission(), (7, 1, 1, '"ubuntu-latest"'))
        self.rediscover_api(8)
        self.assertEqual(admission(), (8, 0, 0, ""))

    def test_row_without_id_loses_admission_unless_github_shows_the_same_repository(self):
        for created, last_seen in ((NOW - 300, NOW - 600),  # created after cipool last saw the name
                                   (START - 86400, None),   # never seen by discovery
                                   (None, NOW - 600),       # no creation time to compare
                                   ("yesterday", NOW - 600), ({"t": 5}, NOW - 600)):  # unreadable
            with self.subTest(created=created, last_seen=last_seen):
                self.db.x("UPDATE repos SET github_id=NULL, enabled=1, workflow_verified=1 WHERE full_name='alice/api'")
                self.legacy_row(last_seen)
                self.rediscover_api(7, created=created)
                self.assertEqual(self.admission(), (7, 0, 0, ""))

    def test_access_change_during_variable_read_blocks_estimated_routing(self):
        add_repo(self.db, "alice/web", enabled=0)
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})

        def transport(method, url, headers, body):
            if method == "GET" and "/actions/variables" in url:
                self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/web'")
            return self.gh(method, url, headers, body)

        self.e.gh.transport = transport
        self.e.router.run(apply=True)
        self.assertEqual(self.db.one("SELECT accessible FROM repos WHERE full_name='alice/web'")["accessible"], 0)
        self.assertEqual(self.gh.vars, {})

        self.e.gh.transport = self.gh
        self.e.router.run(apply=True)
        self.assertIn("alice/api", self.gh.vars)

    def test_rollover_between_scan_and_summary_cannot_authorize_hosted(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        period_end = usage.month_start(NOW + 32 * 86400)
        self.e.router.now = self.e.router.ledger.now = lambda: period_end - 1
        sync = self.e.router.ledger.sync

        def finish_at_rollover(*args):
            result = sync(*args)
            self.assertIsNotNone(result)
            self.assertEqual(result.cutoff, period_end - 1)
            self.e.router.now = self.e.router.ledger.now = lambda: period_end + 1
            return result

        self.e.router.ledger.sync = finish_at_rollover
        decision = self.e.router.run(apply=True)[0]
        self.assertIsNone(decision["used"])
        self.assertEqual(decision["applied"], 0)
        self.assertIsNone(self.owner()["ledger_synced_at"])

    def test_expired_token_keeps_routing_on_calibrated_estimate(self):
        self.e.router.run()
        self.gh.fail_usage.add("alice")
        for _ in range(3):
            row = self.e.router.run()[0]
        self.assertEqual(row["used"], 1920)
        self.assertIn("estimated usage", row["reason"])
        self.assertEqual(self.owner()["usage_source"], "estimated")
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='usage-unreadable' AND resolved_at IS NULL")
        self.assertIn("routing on calibrated estimate", alert["detail"])

    def test_replaced_repository_invalidates_calibration(self):
        self.db.x("UPDATE repos SET github_id=1, last_seen=? WHERE full_name='alice/api'", (NOW,))
        self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)
        self.rediscover_api(2, created=NOW + 60)
        self.assertIsNone(self.e.router.ledger.coverage("alice"))

    def test_calibration_recorded_without_repository_ids_is_ineligible(self):
        self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)
        self.db.x("UPDATE usage_calibration SET repositories=? WHERE owner='alice'", (json.dumps(["alice/api"]),))
        self.assertIsNone(self.e.router.ledger.coverage("alice"))

    def test_lost_repository_access_invalidates_calibrated_fallback(self):
        add_repo(self.db, "alice/web", enabled=0)
        self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)

        self.e.gh.list_repos = lambda _: [{
            "full_name": "alice/api", "owner": {"login": "alice"}, "name": "api", "private": True,
        }]
        self.e.discover()
        self.gh.fail_usage.add("alice")
        plan = self.e.router.run()
        self.assertIsNone(plan[0]["used"])
        self.assertIsNone(self.owner()["coverage"])
        self.assertIsNotNone(self.owner()["ledger_synced_at"])

        self.gh.fail_usage.clear()
        self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)

    def test_fallback_counts_pool_and_other_self_hosted_work_when_configured(self):
        self.e.cfg["self_hosted_counts_against_quota"] = True
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 1920
        self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)

        self.gh.fail_usage.add("alice")
        self.gh.runs["alice/api"].append(run(2))
        self.gh.all_jobs[2] = [
            job(401, START, 60 * 50, labels=("self-hosted", "fleet")),
            job(402, START, 60 * 40, labels=("self-hosted", "other")),
        ]
        decision = self.e.router.run()[0]
        self.assertEqual((decision["used"], decision["target"]), (2010, "fleet"))
        summary = self.e.router.ledger.summary("alice")
        self.assertEqual(summary["hosted_minutes"], 1920)
        self.assertEqual(summary["pool_minutes"], 50)
        self.e.cfg["self_hosted_counts_against_quota"] = False
        self.assertEqual(self.e.router.ledger.summary("alice")["quota_minutes"], 1920)
        self.assertIsNone(self.e.router.ledger.coverage("alice"))

    def test_collects_final_pool_minutes_after_routing_is_disabled(self):
        for change in (("repos", "full_name='alice/api'"), ("owners", "login='alice'")):
            with self.subTest(table=change[0]):
                self.db.x("UPDATE repos SET enabled=1 WHERE full_name='alice/api'")
                self.db.x("UPDATE owners SET enabled=1 WHERE login='alice'")
                table, condition = change
                self.db.x(f"UPDATE {table} SET enabled=0 WHERE {condition}")
                run_id = 2 if table == "repos" else 3
                self.gh.runs["alice/api"].append(run(run_id))
                self.gh.all_jobs[run_id] = [job(400 + run_id, START, 60, labels=("self-hosted", "fleet"))]

                self.gh.calls.clear()
                self.assertEqual(self.e.router.run(apply=True), [])
                self.assertFalse(any("/settings/billing/usage" in path or "/actions/variables" in path
                                     for _, path in self.gh.calls))
                self.assertEqual(self.owner()["pool_minutes"], run_id - 1)

    def test_recalibration_excludes_previously_collected_inaccessible_jobs(self):
        add_repo(self.db, "alice/web", enabled=0)
        self.gh.runs["alice/web"] = [run(2)]
        self.gh.all_jobs[1] = [job(100, START, 400 * 60)]
        self.gh.all_jobs[2] = [job(401, START, 600 * 60)]
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 1000
        self.e.router.run()
        self.assertEqual(self.owner()["coverage"], 1.0)

        self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/web'")
        self.e.router.run()
        self.assertEqual(self.owner()["estimate_used"], 1000)
        self.assertEqual(self.e.router.ledger.summary("alice", repos=("alice/api",))["hosted_minutes"], 400)
        self.assertIsNone(self.owner()["coverage"])

    def test_lost_access_does_not_erase_known_quota_use(self):
        add_repo(self.db, "alice/web", enabled=0)
        self.gh.runs["alice/web"] = [run(2)]
        self.gh.all_jobs[1] = [job(100, START, 400 * 60)]
        self.gh.all_jobs[2] = [job(401, START, 1700 * 60)]
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.e.router.run()

        self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/web'")
        decision = self.e.router.run(apply=True)[0]
        self.assertEqual((decision["used"], decision["target"]), (2100, "fleet"))
        self.assertEqual(self.gh.vars["alice/api"], '["self-hosted", "fleet"]')

    def test_preweighted_billing_and_raw_windows_jobs_have_the_same_quota_weight(self):
        self.e.cfg["apply_sku_multipliers"] = False
        self.gh.usage["alice"]["usageItems"] = [{"product": "actions", "sku": "windows", "quantity": 200}]
        self.gh.all_jobs[1] = [job(100, START, 100 * 60, labels=("windows-latest",))]
        self.assertEqual(self.e.router.run()[0]["used"], 200)
        self.assertEqual(self.owner()["estimate_used"], 200)
        self.assertEqual(self.owner()["coverage"], 1.0)
        self.e.cfg["apply_sku_multipliers"] = True
        self.assertIsNone(self.e.router.ledger.coverage("alice"))

    def test_malformed_job_timestamp_cannot_block_another_accounts_estimate(self):
        self.db.x("INSERT INTO owners(login,usage_mode) VALUES('bob','estimate')")
        add_repo(self.db, "bob/web")
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.gh.all_jobs[1][0]["completed_at"] = 17
        self.gh.runs["bob/web"] = [run(2)]
        self.gh.all_jobs[2] = [job(401, START, 60)]

        plan = {decision["owner"]: decision for decision in self.e.router.run()}
        self.assertIsNone(plan["alice"]["used"])
        self.assertEqual(plan["bob"]["used"], 1.25)

    def test_malformed_billing_holds_without_calibration(self):
        self.gh.usage["alice"]["usageItems"][0].pop("quantity")
        row = self.e.router.run()[0]
        self.assertIsNone(row["remaining"])
        self.assertIn("holding existing routing", row["reason"])

    def test_open_alert_tracks_loss_of_fallback(self):
        self.e.router.run()
        self.gh.fail_usage.add("alice")
        for _ in range(3):
            self.e.router.run()
        self.gh.fail_runs.add("alice/api")
        self.e.router.run()
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='usage-unreadable' AND resolved_at IS NULL")
        self.assertNotIn("calibrated estimate", alert["detail"])

    def test_no_fallback_without_calibration(self):
        self.gh.fail_usage.add("alice")
        row = self.e.router.run()[0]
        self.assertIsNone(row["remaining"])
        self.assertIn("usage unknown", row["reason"])

    def test_estimate_mode_never_calls_billing_and_adds_margin(self):
        self.assertIsNone(apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"}))
        row = self.e.router.run()[0]
        self.assertFalse(any("/settings/billing/usage" in c[1] for c in self.gh.calls))
        self.assertEqual(row["used"], 1920 * 1.25)
        self.assertEqual(row["target"], "fleet")
        self.assertEqual(self.owner()["usage_source"], "estimated")

    def test_estimate_mode_holds_when_the_ledger_is_unavailable(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.gh.fail_runs.add("alice/api")
        row = self.e.router.run()[0]
        self.assertIsNone(row["remaining"])

    def test_exact_routing_writes_before_any_ledger_hits_rate_limit(self):
        self.db.x("INSERT INTO owners(login) VALUES('bob')")
        add_repo(self.db, "bob/web")
        for login in ("alice", "bob"):
            self.gh.usage[login] = {"usageItems": [{"product": "actions", "sku": "linux", "quantity": 2100}]}
        self.gh.run_errors = {name: (429, {"Retry-After": "60"}) for name in ("alice/api", "bob/web")}

        plan = self.e.router.run(apply=True)  # Simulated GitHub transport.
        self.assertEqual([(row["target"], row["applied"]) for row in plan], [("fleet", 1), ("fleet", 1)])
        first_listing = next(i for i, (_, path) in enumerate(self.gh.calls) if "actions/runs?created=" in path)
        writes = [i for i, (method, path) in enumerate(self.gh.calls)
                  if method in ("POST", "PATCH") and "/actions/variables" in path]
        self.assertEqual(len(writes), 2)
        self.assertTrue(all(i < first_listing for i in writes))
        self.assertIsNone(self.owner()["ledger_synced_at"])

    def test_ledger_rate_limit_pauses_a_shared_token_until_it_clears(self):
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 2100
        self.gh.run_errors = {"alice/api": (429, {"Retry-After": "60"})}
        fleet = self.e.router.run(apply=True)[0]
        self.assertEqual((fleet["target"], fleet["applied"]), ("fleet", 1))
        self.assertEqual(self.gh.vars["alice/api"], fleet["value"])
        self.assertIsNotNone(self.e.router.ledger.pending_cutoff("alice"))

        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 100
        sent = len(self.gh.calls)
        row = self.e.router.run(apply=True)[0]  # Simulated GitHub transport, inside the token's backoff.
        # One token serves billing and repository requests here, so billing waits too and routing holds.
        self.assertEqual((row["target"], row["applied"], row["used"]), ("fleet", 0, None))
        self.assertEqual(self.gh.vars["alice/api"], fleet["value"])
        self.assertEqual(self.gh.calls[sent:], [], "nothing may be sent with a rate-limited token")
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='variable-write' AND resolved_at IS NULL"))

        self.e.gh.backoff_until.clear()  # Retry-After elapsed
        self.gh.run_errors = {}
        row = self.e.router.run(apply=True)[0]
        self.assertEqual((row["target"], row["applied"]), ("hosted", 1))
        self.assertEqual(self.gh.vars["alice/api"], row["value"])
        self.assertIsNotNone(self.owner()["ledger_synced_at"], "the pending scan resumes and finishes")

    def test_ledger_rate_limit_defers_a_route_change_on_a_separate_repository_token(self):
        class AppTokens:  # an App installation token for repositories, a user sign-in for billing
            def token(self, owner, purpose="repo"):
                return f"tok-{owner}-{'user' if purpose == 'plan' else 'installation'}"

            def kind(self, owner, purpose="repo"):
                return "app"
        self.e.gh.tokens = AppTokens()
        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 2100
        self.gh.run_errors = {"alice/api": (429, {"Retry-After": "60"})}
        fleet = self.e.router.run(apply=True)[0]
        self.assertEqual((fleet["target"], fleet["applied"]), ("fleet", 1))

        self.gh.usage["alice"]["usageItems"][0]["quantity"] = 100
        sent = len(self.gh.calls)
        row = self.e.router.run(apply=True)[0]  # billing reads; the installation token is still limited
        self.assertEqual((row["target"], row["applied"], row["used"]), ("hosted", 0, 100))
        self.assertIn("deferred until the GitHub rate limit allows it", row["reason"])
        self.assertEqual([path for _, path in self.gh.calls[sent:] if "/repos/" in path], [])
        self.assertEqual(self.gh.vars["alice/api"], fleet["value"])
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='variable-write' AND resolved_at IS NULL"))

        self.e.gh.backoff_until.clear()
        self.gh.run_errors = {}
        row = self.e.router.run(apply=True)[0]
        self.assertEqual((row["target"], row["applied"]), ("hosted", 1))

    def test_policy_change_during_variable_read_blocks_the_write(self):
        for change in (None, {"allowance_minutes": 4000}, {"reserve_minutes": 500}):
            with self.subTest(change=change):
                e, db, gh = engine()
                self.addCleanup(db._mem.close)
                add_repo(db, "alice/api")
                gh.usage["alice"] = {"usageItems": [{"product": "actions", "sku": "linux", "quantity": 2100}]}

                def transport(method, url, headers, body):
                    if method == "GET" and "/actions/variables" in url and change:
                        apply_change(db, "owner", {"login": "alice", **change})
                    return gh(method, url, headers, body)

                e.gh.transport = transport
                row = e.router.run(apply=True)[0]
                self.assertEqual(row["target"], "fleet")
                self.assertEqual("alice/api" in gh.vars, change is None)

    def test_calibration_expiring_during_variable_read_blocks_the_fallback_write(self):
        for expire in (False, True):
            with self.subTest(expire=expire):
                e, db, gh = engine()
                self.addCleanup(db._mem.close)
                add_repo(db, "alice/api")
                db.x("DELETE FROM owners WHERE login='bob'")
                gh.runs, gh.all_jobs = self.gh.runs, self.gh.all_jobs
                gh.usage["alice"] = self.gh.usage["alice"]
                e.router.run()  # Dry run calibrates from the exact reading.
                gh.fail_usage.add("alice")

                def transport(method, url, headers, body):
                    if method == "GET" and "/actions/variables" in url and expire:
                        db.x("DELETE FROM usage_calibration")
                    return gh(method, url, headers, body)

                e.gh.transport = transport
                row = e.router.run(apply=True)[0]
                self.assertIn("estimated usage", row["reason"])
                self.assertEqual("alice/api" in gh.vars, not expire)

    def test_ledger_failure_does_not_break_exact_routing(self):
        self.gh.fail_runs.add("alice/api")
        row = self.e.router.run()[0]
        self.assertEqual(row["used"], 1900)
        self.assertIsNone(self.owner()["ledger_synced_at"])

    def test_incomplete_scan_invalidates_old_estimate(self):
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.assertIsNotNone(self.e.router.run()[0]["remaining"])
        self.assertIsNotNone(self.owner()["ledger_synced_at"])
        self.gh.runs["alice/api"].append(run(2))
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        self.assertIsNone(self.e.router.run()[0]["remaining"])
        self.assertIsNone(self.owner()["ledger_synced_at"])
        self.assertIsNone(self.owner()["remaining"])
        self.assertEqual(self.owner()["usage_source"], "")
        self.assertIsNotNone(self.e.router.run()[0]["remaining"])

    def test_router_shares_request_budget_between_accounts(self):
        self.db.x("INSERT INTO owners(login,usage_mode) VALUES('bob','estimate')")
        add_repo(self.db, "bob/web")
        apply_change(self.db, "owner", {"login": "alice", "usage_mode": "estimate"})
        self.gh.runs.clear()
        self.e.cfg["usage"] = {"max_requests_per_cycle": 1}
        for owner in ("alice", "bob"):
            before = len(self.gh.calls)
            plan = self.e.router.run()
            self.assertEqual(len(self.gh.calls) - before, 1)
            self.assertEqual([row["owner"] for row in plan if row["remaining"] is not None], [owner])

    def test_usage_mode_validation(self):
        self.assertIsNotNone(apply_change(self.db, "owner", {"login": "alice", "usage_mode": "guess"}))


class Surfaces(unittest.TestCase):
    def test_invalid_rate_keeps_exact_routing_and_the_dashboard_available(self):
        e, db, gh = engine()
        self.addCleanup(db._mem.close)
        add_repo(db, "alice/api")
        gh.runs["alice/api"] = [run(1)]
        gh.all_jobs[1] = [job(1, START, 600)]
        gh.usage["alice"] = {"usageItems": [{"product": "actions", "sku": "linux", "quantity": 1900}]}
        e.cfg["usage"] = {"rates_usd": {"linux": "six tenths of a cent"}}
        row = next(r for r in e.router.run(apply=True) if r["owner"] == "alice")
        self.assertEqual((row["used"], row["applied"]), (1900, 1))
        self.assertEqual(db.one("SELECT usage_source FROM owners WHERE login='alice'")["usage_source"], "exact")
        owner = next(o for o in e.snapshot()["owners"] if o["login"] == "alice")
        self.assertEqual((owner["hosted_usd"], owner["pool_minutes"], owner["pool_saved_usd"]), (None, None, None))
        self.assertIsNone(e.snapshot()["pool_saved_usd"])
        self.assertEqual(github_detail({**e.snapshot(), "auth": {}})["accounts"][0]["pool_minutes"], 0)

        for rate in (-0.006, float("nan"), True, None):
            with self.subTest(rate=rate):
                e.cfg["usage"] = {"rates_usd": {"linux": rate}}
                with self.assertRaises(ValueError):
                    e.router.ledger.summary("alice")
        e.cfg["usage"] = {"rates_usd": {"linux": "0.006"}}  # a quoted number is still a number
        self.assertEqual(e.router.ledger.summary("alice")["hosted_usd"], 0.06)

    def test_snapshot_savings_roll_over_for_disabled_accounts(self):
        e, db, _ = engine()
        add_repo(db, "alice/api")
        db.x("UPDATE owners SET enabled=0, pool_minutes=20, pool_saved_usd=0.12 WHERE login='alice'")
        db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at)
                VALUES(1,1,1,'alice','alice/api','pool',20,?)""", (NOW,))
        owner = next(o for o in e.snapshot()["owners"] if o["login"] == "alice")
        self.assertEqual(owner["pool_minutes"], 20)
        e.now = e.router.now = e.router.ledger.now = lambda: NOW + 32 * 86400
        owner = next(o for o in e.snapshot()["owners"] if o["login"] == "alice")
        self.assertEqual(owner["pool_minutes"], 0)
        self.assertEqual(owner["pool_saved_usd"], 0)

    def test_status_reflects_estimate_mode(self):
        e, db, _ = engine()
        add_repo(db, "alice/api")
        apply_change(db, "owner", {"login": "alice", "usage_mode": "estimate"})
        db.x("UPDATE owners SET ledger_synced_at=?, pool_minutes=42, pool_saved_usd=0.25 WHERE login='alice'", (NOW,))
        snap = e.snapshot()
        snap["auth"] = {"configured": True, "slug": "cipool-test", "owners": {"bob": {"signed_in": True}}}
        accounts = {a["login"]: a for a in github_detail(snap)["accounts"]}
        self.assertEqual(accounts["alice"]["usage_mode"], "estimate")
        self.assertIsNone(accounts["alice"]["next_action"])  # no sign-in needed in estimate mode
        billing = {c["id"]: c for c in integrations(snap, e.cfg, {})}["billing"]
        self.assertEqual(billing["status"], "connected")
        self.assertIn("1 estimated", billing["summary"])
        steps = {s["id"]: s["state"] for s in onboarding(snap, e.cfg)["steps"]}
        self.assertEqual(steps["authorize_billing"], "done")


if __name__ == "__main__":
    unittest.main()


class LegacyUpgrade(unittest.TestCase):
    """A database from before repositories had an access flag, holding one repository that left the account."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "cipool.db")
        with closing(sqlite3.connect(path)) as c, c:
            c.execute("""CREATE TABLE repos(  -- as released before the access flag and GitHub IDs
                full_name TEXT PRIMARY KEY, owner TEXT, name TEXT, private INTEGER, archived INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 0, priority INTEGER DEFAULT 5, max_slots INTEGER DEFAULT 0,
                expected_job_minutes INTEGER DEFAULT 6, concurrent_jobs INTEGER DEFAULT 1,
                workflow_verified INTEGER NOT NULL DEFAULT 0, jobs_checked_at REAL, jobs_poll_started_at REAL,
                ci_runner TEXT DEFAULT '', last_seen REAL)""")
            insert = "INSERT INTO repos(full_name,owner,name,private,enabled,workflow_verified,last_seen) VALUES(?,?,?,1,?,?,?)"
            c.execute(insert, ("alice/api", "alice", "api", 1, 1, START))
            c.execute(insert, ("alice/gone", "alice", "gone", 0, 0, START))  # removed while the old version ran
        self.db = DB(path)
        self.gh = LedgerGitHub()
        cfg = json.loads(json.dumps(DEFAULTS))
        cfg["placement"]["enabled"] = False
        self.e = Engine(self.db, gh=GH(FakeTokens(), transport=self.gh), cfg=cfg, run=FakeShell(), now=lambda: NOW)
        self.db.x("INSERT INTO owners(login,token_ok) VALUES('alice',1)")
        self.gh.run_errors["alice/gone"] = (404, {})

    def runs_listed(self):
        return {call[1].split("/")[2] + "/" + call[1].split("/")[3] for call in self.gh.calls if "?created=" in call[1]}

    def test_removed_repository_is_not_scanned_before_discovery_confirms_the_scope(self):
        self.e.router.run()
        self.assertNotIn("alice/gone", self.runs_listed(), "a repository that no longer exists stalls the scan")
        self.e.gh.list_repos = lambda _: [{"id": 7, "full_name": "alice/api", "owner": {"login": "alice"},
                                           "name": "api", "private": True, "created_at": iso(START - 86400)}]
        self.e.discover()
        self.e.router.run()
        self.assertEqual(self.runs_listed(), {"alice/api"})
        self.assertIsNotNone(self.db.one("SELECT ledger_synced_at FROM owners WHERE login='alice'")["ledger_synced_at"])
        rows = {r["full_name"]: (r["accessible"], r["enabled"]) for r in self.db.q("SELECT * FROM repos")}
        self.assertEqual(rows, {"alice/api": (1, 1), "alice/gone": (0, 0)})

    def test_unconfirmed_repository_gets_no_runner_before_discovery(self):
        add_machine(self.db, "home", slots=1)
        self.gh.runs_["alice/api"] = [{"id": 9, "status": "queued", "name": "CI", "event": "push",
                                       "head_repository": {"full_name": "alice/api"}}]
        self.gh.jobs_[9] = [{"id": 90, "name": "build", "status": "queued", "labels": ["self-hosted", "fleet"],
                             "created_at": iso(NOW - 60), "html_url": "u"}]
        self.db.put("apply", "1")
        self.e.collect()
        self.assertEqual(self.e.demand(), [])
        self.e.dispatch(apply=True)
        self.assertEqual(self.gh.jit_n, 0, "a repository discovery has not confirmed must not get a runner")
        self.assertFalse([c for c in self.gh.calls if "/actions/runs?status=" in c[1]], "nor be polled")
        self.e.gh.list_repos = lambda _: [{"id": 7, "full_name": "alice/api", "owner": {"login": "alice"},
                                           "name": "api", "private": True, "created_at": iso(START - 86400)}]
        self.e.discover()
        self.db.x("UPDATE machines SET online=1, probe_checked_at=?", (NOW,))
        self.gh.repos["alice/api"] = {"id": 7}
        self.e.collect()
        self.assertEqual([j["id"] for j in self.e.demand()], [90])
