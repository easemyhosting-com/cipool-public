"""SIMULATED: pool recommendations from the usage ledger. Fake GitHub transport, in-memory or temp SQLite.

Nothing here reads real job history; the API route runs on 127.0.0.1 only.
"""
import json, os, sqlite3, sys, tempfile, time, unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_cli
import test_server_paths
from test_cipool import NOW, add_repo
from test_usage_ledger import START, engine, job, run
from cipool import recommend, usage
from cipool.db import DB

RATES = usage.rates(usage.settings({}))
OPTS = recommend.settings({})


def row(minutes, kind="linux", workflow="CI", job_name="lint", repo="acme/api", owner="acme"):
    return {"owner": owner, "repo": repo, "workflow": workflow, "job_name": job_name, "kind": kind,
            "minutes": minutes}


def by_job(result):
    return {r["job"]: r for r in result["recommendations"]}


class Pure(unittest.TestCase):
    def test_small_standard_linux_job_is_a_pool_candidate_with_priced_savings(self):
        rows = [row(2), row(3), row(4, kind="linux_slim"), row(1, kind="pool")]
        r = by_job(recommend.recommend(rows, OPTS, RATES))["lint"]
        self.assertEqual(r["recommendation"], "pool")
        self.assertEqual((r["runs"], r["minutes"], r["kinds"]), (4, 10, ["linux", "linux_slim", "pool"]))
        # Only hosted minutes would be saved: 5 linux x weight 1 + 4 slim x weight 1; pool minutes cost nothing.
        self.assertEqual(r["saved_minutes"], 9)
        self.assertEqual(r["saved_usd"], round(5 * 0.006 + 4 * 0.002, 2))

    def test_timing_keeps_runner_samples_and_missing_queue_times_separate(self):
        rows = [dict(row(1), timing_runner="hosted", run_seconds=10, queue_seconds=None),
                dict(row(1), timing_runner="hosted", run_seconds=30, queue_seconds=0),
                dict(row(0, kind="self_hosted"), timing_runner="self_hosted", run_seconds=0, queue_seconds=5),
                row(5)]
        timing = by_job(recommend.recommend(rows, OPTS, RATES))["lint"]["timing"]
        self.assertEqual(timing["hosted"], {"samples": 2, "run_p50_seconds": 20, "run_p90_seconds": 28,
                                          "queue_samples": 1, "queue_p50_seconds": 0, "queue_p90_seconds": 0,
                                          "run_max_seconds": 30, "near_runtime_limit": 0, "at_runtime_limit": 0})
        self.assertEqual(timing["self_hosted"]["run_p50_seconds"], 0)

    def test_self_hosted_outlier_prevents_pool_recommendation_even_with_a_low_p90(self):
        rows = [row(2) for _ in range(50)]
        rows += [dict(row(minutes, kind="pool"), timing_runner="self_hosted", run_seconds=seconds)
                 for minutes, seconds in ((32, 1919), (32, 1920), (40, 2399), (40, 2400), (41, 2410))]
        result = by_job(recommend.recommend(rows, OPTS, RATES))["lint"]
        self.assertEqual(result["timing"]["self_hosted"]["near_runtime_limit"], 2)
        self.assertEqual(result["timing"]["self_hosted"]["at_runtime_limit"], 2)
        self.assertEqual(result["timing"]["self_hosted"]["run_max_seconds"], 2410)
        self.assertEqual(result["p90_minutes"], 2)
        self.assertEqual(result["recommendation"], "keep_hosted")
        self.assertIn("40-minute", result["reason"])
        self.assertEqual(result["saved_minutes"], 0)

    def test_threshold_is_inclusive_on_p90(self):
        rows = [row(15, job_name="edge") for _ in range(3)] + [row(16, job_name="over") for _ in range(3)]
        r = by_job(recommend.recommend(rows, OPTS, RATES))
        self.assertEqual(r["edge"]["recommendation"], "pool")
        self.assertEqual(r["over"]["recommendation"], "keep_hosted")
        self.assertIn("heavy", r["over"]["reason"])
        self.assertEqual(r["over"]["saved_minutes"], 0)

    def test_p90_not_median_decides(self):
        rows = [row(2) for _ in range(8)] + [row(60), row(60)]
        r = by_job(recommend.recommend(rows, OPTS, RATES))["lint"]
        self.assertEqual(r["median_minutes"], 2)
        self.assertGreater(r["p90_minutes"], 15)
        self.assertEqual(r["recommendation"], "keep_hosted")

    def test_custom_threshold_and_min_runs(self):
        opts = recommend.settings({"recommend": {"max_pool_minutes": 30, "min_runs": 5}})
        rows = [row(20) for _ in range(4)]
        self.assertEqual(by_job(recommend.recommend(rows, opts, RATES))["lint"]["recommendation"],
                         "insufficient_data")
        self.assertEqual(by_job(recommend.recommend(rows + [row(20)], opts, RATES))["lint"]["recommendation"], "pool")

    def test_too_few_runs_is_insufficient_data(self):
        r = by_job(recommend.recommend([row(1), row(1)], OPTS, RATES))["lint"]
        self.assertEqual((r["recommendation"], r["saved_minutes"]), ("insufficient_data", 0))

    def test_windows_macos_arm_and_unrecognized_runners_stay_hosted_even_with_few_runs(self):
        for kind, word in (("windows", "Windows"), ("macos", "macOS"), ("linux_arm", "Arm"),
                           ("unknown", "larger"), ("self_hosted", "self-hosted")):
            rows = [row(1), row(1), row(1, kind=kind)]
            r = by_job(recommend.recommend(rows, OPTS, RATES))["lint"]
            self.assertEqual(r["recommendation"], "keep_hosted", kind)
            self.assertIn(word, r["reason"])
            self.assertEqual(r["saved_minutes"], 0)

    def test_all_pool_runs_are_already_pool(self):
        r = by_job(recommend.recommend([row(30, kind="pool")], OPTS, RATES))["lint"]
        self.assertEqual((r["recommendation"], r["saved_minutes"]), ("already_pool", 0))

    def test_rows_without_names_are_only_counted_as_unattributed(self):
        rows = [row(5, workflow=None), row(7, job_name=None), row(3, workflow=""), row(2)]
        result = recommend.recommend(rows, OPTS, RATES)
        self.assertEqual(list(by_job(result)), ["lint"])
        self.assertEqual(by_job(result)["lint"]["runs"], 1)
        self.assertEqual((result["totals"]["unattributed_jobs"], result["totals"]["unattributed_minutes"]), (3, 15))

    def test_zero_minute_jobs_are_ignored(self):
        rows = [row(2), row(2), row(2), row(0, kind="unknown")]
        r = by_job(recommend.recommend(rows, OPTS, RATES))["lint"]
        self.assertEqual((r["recommendation"], r["runs"]), ("pool", 3))

    def test_groups_by_owner_repo_workflow_and_job(self):
        rows = [row(1), row(1, workflow="Release"), row(1, repo="acme/web"), row(1, owner="other", repo="other/api")]
        self.assertEqual(len(recommend.recommend(rows, OPTS, RATES)["recommendations"]), 4)

    def test_sorting_and_totals(self):
        rows = ([row(1, job_name="small") for _ in range(3)] + [row(10, job_name="big") for _ in range(3)]
                + [row(40, job_name="heavy") for _ in range(3)] + [row(5, kind="pool", job_name="done")]
                + [row(1, job_name="new")])
        result = recommend.recommend(rows, OPTS, RATES)
        self.assertEqual([r["job"] for r in result["recommendations"]], ["big", "small", "heavy", "done", "new"])
        self.assertEqual(result["totals"]["saved_minutes"], 33)
        self.assertEqual(result["totals"]["saved_usd"], round(33 * 0.006, 2))
        self.assertEqual(result["totals"]["candidates"], 2)

    def test_custom_rates_change_usd(self):
        rates = usage.rates(usage.settings({"usage": {"rates_usd": {"linux": 0.01}}}))
        result = recommend.recommend([row(10) for _ in range(3)], OPTS, rates)
        self.assertEqual(result["totals"]["saved_usd"], 0.3)

    def test_owner_allowance_is_reported(self):
        owners = [{"login": "acme", "allowance_minutes": 2000, "remaining": 812.7},
                  {"login": "other", "allowance_minutes": 2000, "remaining": None}]
        result = recommend.recommend([], OPTS, RATES, owners=owners)
        self.assertEqual(result["owners"], [
            {"owner": "acme", "allowance_minutes": 2000, "remaining_minutes": 812,
             "ledger_synced_at": None, "latest_timed_job_at": None},
            {"owner": "other", "allowance_minutes": 2000, "remaining_minutes": None,
             "ledger_synced_at": None, "latest_timed_job_at": None},
        ])

    def test_settings_validation(self):
        self.assertEqual(OPTS, {"max_pool_minutes": 15, "min_runs": 3, "lookback_days": 0})
        for bad in ({"max_pool_minutes": 0}, {"min_runs": True}, {"lookback_days": 1.5}, {"lookback_days": 400},
                    {"typo": 1}):
            with self.assertRaises(ValueError, msg=bad):
                recommend.settings({"recommend": bad})

    def test_window_start(self):
        self.assertEqual(recommend.window_start(NOW, 0, usage.month_start), START)
        self.assertEqual(recommend.window_start(NOW, 7, usage.month_start), NOW - 7 * 86400)


def store(db, jid, minutes, kind="linux", workflow="CI", job_name="lint", repo="alice/api", owner="alice",
          completed=None):
    db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,workflow,job_name,labels)
            VALUES(?,?,1,?,?,?,?,?,?,?,'[]')""",
         (jid, jid, owner, repo, kind, minutes, START + 3600 if completed is None else completed, workflow, job_name))


class EngineQuery(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _ = engine()
        self.addCleanup(self.db._mem.close)
        add_repo(self.db, "alice/api")
        add_repo(self.db, "alice/site", private=0)
        add_repo(self.db, "bob/app")

    def test_window_owner_and_private_repo_filters(self):
        for jid in range(1, 4):
            store(self.db, jid, 2)
        store(self.db, 4, 2, completed=START - 3600)            # last month
        store(self.db, 5, 2, repo="alice/site")                # public: never reported
        store(self.db, 6, 2, repo="alice/gone")                # not tracked
        store(self.db, 7, 2, owner="bob", repo="bob/app")
        result = self.e.recommendations()
        self.assertEqual({(r["repo"], r["runs"]) for r in result["recommendations"]}, {("alice/api", 3), ("bob/app", 1)})
        self.assertEqual(result["window"]["label"], "month to date")
        only = self.e.recommendations("alice")
        self.assertEqual([r["repo"] for r in only["recommendations"]], ["alice/api"])
        self.assertEqual([o["owner"] for o in only["owners"]], ["alice"])
        self.assertEqual(self.e.recommendations(days=30)["recommendations"][0]["runs"], 4)

    def test_fresh_measured_job_is_visible_without_a_verified_usage_scan(self):
        store(self.db, 1, 2)
        store(self.db, 2, 2, completed=START + 7200)
        self.db.x("UPDATE usage_jobs SET timing_runner='hosted', run_seconds=60 WHERE job_id=1")
        owner = self.e.recommendations("alice")["owners"][0]
        self.assertEqual(owner["latest_timed_job_at"], START + 3600)
        self.assertIsNone(owner["ledger_synced_at"])

    def test_worker_timing_uses_only_a_matching_cipool_runner_record(self):
        store(self.db, 1, 36, kind="pool")
        store(self.db, 2, 28, kind="pool")
        self.db.x("UPDATE usage_jobs SET timing_runner='self_hosted', run_seconds=minutes*60")
        self.db.x("INSERT INTO jobs(id,repo,runner_name) VALUES(1,'alice/api','cipool-1'),(2,'alice/api','cipool-2')")
        self.db.x("""INSERT INTO runners(name,machine,repo,state)
                     VALUES('cipool-1','worker-a','alice/api','gone'),('cipool-2','other-worker','bob/app','gone')""")
        result = by_job(self.e.recommendations("alice"))["lint"]
        self.assertEqual(result["timing"]["self_hosted"]["samples"], 2)
        self.assertEqual([(r["worker"], r["samples"], r["run_max_seconds"]) for r in result["pool_workers"]],
                         [("worker-a", 1, 2160)])

    def test_rejects_bad_days_and_writes_nothing(self):
        with self.assertRaises(ValueError):
            self.e.recommendations(days=-1)
        before = self.db.q("SELECT * FROM repos ORDER BY full_name"), self.db.q("SELECT * FROM settings")
        store(self.db, 1, 2)
        self.e.recommendations()
        self.assertEqual(before, (self.db.q("SELECT * FROM repos ORDER BY full_name"), self.db.q("SELECT * FROM settings")))

    def test_snapshot_uses_hosted_median_and_excludes_inaccessible_repo(self):
        store(self.db, 1, 3)
        store(self.db, 2, 20, kind="pool")
        add_repo(self.db, "alice/old")
        self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/old'")
        store(self.db, 3, 40, repo="alice/old", kind="pool")
        self.db.x("UPDATE usage_jobs SET run_seconds=125 WHERE job_id=1")
        owner = next(o for o in self.e.snapshot()["owners"] if o["login"] == "alice")
        self.assertEqual(owner["pool_minutes"], 20)
        self.assertEqual(owner["pool_saved_usd"], 0.02)
        self.assertEqual(self.e.comparison("alice", days=0)["totals"]["pool_runs"], 1)

    def test_bad_recommend_config_fails_at_startup(self):
        from test_cipool import make_engine
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db._mem.close)
        e.cfg["recommend"] = {"min_runs": 0}
        with self.assertRaises(ValueError):
            type(e)(db, gh=e.gh, cfg=e.cfg, run=e.run, now=e.now)


def named(jid, start, seconds, workflow="CI", name="lint", **kw):
    out = job(jid, start, seconds, **kw)
    out.update(workflow_name=workflow, name=name)
    return out


class LedgerNames(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.gh = engine()
        self.addCleanup(self.db._mem.close)
        add_repo(self.db, "alice/api")
        self.ledger = self.e.router.ledger

    def test_names_and_labels_are_stored(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [named(11, START + 100, 90, labels=("ubuntu-latest",))]
        self.assertTrue(self.ledger.sync("alice"))
        stored = self.db.one("SELECT workflow, job_name, labels FROM usage_jobs WHERE job_id=11")
        self.assertEqual(stored, {"workflow": "CI", "job_name": "lint", "labels": '["ubuntu-latest"]'})

    def test_untrusted_names_are_cleaned_and_capped(self):
        self.gh.runs["alice/api"] = [run(1)]
        evil = named(11, START + 100, 90, workflow="CI\x1b[31m\n" + "w" * 500, name="te‮st\x00")
        evil["labels"] = ["ubuntu-latest\r\n", 7, "x" * 300] + [f"l{i}" for i in range(40)]
        missing = named(12, START + 100, 90)
        del missing["workflow_name"], missing["name"]
        self.gh.all_jobs[1] = [evil, missing]
        self.assertTrue(self.ledger.sync("alice"))
        stored = self.db.one("SELECT workflow, job_name, labels FROM usage_jobs WHERE job_id=11")
        self.assertEqual(stored["workflow"], "CI[31m" + "w" * (usage.MAX_NAME - 6))
        self.assertEqual(stored["job_name"], "test")
        labels = json.loads(stored["labels"])
        self.assertEqual(labels[0], "ubuntu-latest")
        self.assertEqual(len(labels[1]), usage.MAX_LABEL)
        self.assertLessEqual(len(labels), usage.MAX_LABELS)
        # A missing name is stored empty, not NULL, so it counts as unattributed and is not refetched.
        self.assertEqual(self.db.one("SELECT workflow, job_name FROM usage_jobs WHERE job_id=12"),
                         {"workflow": "", "job_name": ""})

    def test_rescan_backfills_legacy_rows_without_changing_minutes(self):
        self.gh.runs["alice/api"] = [run(1), run(2)]
        self.gh.all_jobs[1] = [named(11, START + 100, 90), named(12, START + 400, 700, name="build")]
        self.gh.all_jobs[2] = [named(21, START + 900, 300, labels=("windows-latest",), name="win")]
        self.assertTrue(self.ledger.sync("alice"))
        before = self.ledger.summary("alice")
        # Simulate rows written by the previous version: no names, run already recorded.
        self.db.x("UPDATE usage_jobs SET workflow=NULL, job_name=NULL, labels=NULL")
        fetches = lambda: len([c for c in self.gh.calls if "filter=all" in c[1]])
        calls = fetches()
        self.assertTrue(self.ledger.sync("alice"))
        self.assertEqual(fetches(), calls + 2)  # each recorded run fetched once more
        self.assertEqual(self.db.q("SELECT job_id, workflow, job_name FROM usage_jobs ORDER BY job_id"),
                         [{"job_id": 11, "workflow": "CI", "job_name": "lint"},
                          {"job_id": 12, "workflow": "CI", "job_name": "build"},
                          {"job_id": 21, "workflow": "CI", "job_name": "win"}])
        self.assertEqual(self.ledger.summary("alice"), before)
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM usage_jobs")["c"], 3)
        self.ledger.sync("alice")
        self.assertEqual(fetches(), calls + 2)  # filled: not fetched again

    def test_names_never_overwrite_stored_values(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [named(11, START + 100, 90)]
        self.assertTrue(self.ledger.sync("alice"))
        self.db.x("UPDATE usage_jobs SET job_name=NULL")  # a recorded run with a partly missing row is not refetched
        self.db.x("DELETE FROM usage_runs")
        self.gh.all_jobs[1] = [named(11, START + 100, 90, workflow="Renamed", name="lint2")]
        self.assertTrue(self.ledger.sync("alice"))
        self.assertEqual(self.db.one("SELECT workflow, job_name FROM usage_jobs WHERE job_id=11"),
                         {"workflow": "CI", "job_name": "lint2"})

    def test_legacy_job_github_no_longer_lists_is_marked_and_not_refetched(self):
        self.gh.runs["alice/api"] = [run(1)]
        self.gh.all_jobs[1] = [named(11, START + 100, 90)]
        self.assertTrue(self.ledger.sync("alice"))
        self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at)
                     VALUES(99,1,1,'alice','alice/api','linux',4,?)""", (START + 50,))
        self.db.x("UPDATE usage_jobs SET workflow=NULL")
        self.assertTrue(self.ledger.sync("alice"))
        self.assertEqual(self.db.one("SELECT workflow, job_name, labels, minutes FROM usage_jobs WHERE job_id=99"),
                         {"workflow": "", "job_name": "", "labels": "[]", "minutes": 4})
        calls = len([c for c in self.gh.calls if "filter=all" in c[1]])
        self.ledger.sync("alice")
        self.assertEqual(len([c for c in self.gh.calls if "filter=all" in c[1]]), calls)

    def test_last_month_legacy_rows_are_not_refetched(self):
        self.gh.runs["alice/api"] = [run(1, created=START - 86400)]
        self.gh.all_jobs[1] = [named(11, START - 7200, 90)]
        self.assertTrue(self.ledger.sync("alice"))
        self.db.x("UPDATE usage_jobs SET workflow=NULL")
        calls = len([c for c in self.gh.calls if "filter=all" in c[1]])
        self.ledger.sync("alice")
        self.assertEqual(len([c for c in self.gh.calls if "filter=all" in c[1]]), calls)


OLD_USAGE_JOBS = """CREATE TABLE usage_jobs(
  job_id INTEGER PRIMARY KEY, run_id INTEGER, run_attempt INTEGER, owner TEXT, repo TEXT,
  kind TEXT, minutes INTEGER, completed_at REAL)"""


class Migration(unittest.TestCase):
    def test_old_usage_jobs_gains_nullable_name_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            c = sqlite3.connect(path)
            c.execute(OLD_USAGE_JOBS)
            c.execute("INSERT INTO usage_jobs VALUES(1,1,1,'acme','acme/api','linux',3,?)", (START + 60,))
            c.commit()
            c.close()
            db = DB(path)
            columns = {r["name"] for r in db.q("PRAGMA table_info(usage_jobs)")}
            self.assertLessEqual({"workflow", "job_name", "labels"}, columns)
            self.assertEqual(db.one("SELECT minutes, workflow, job_name, labels FROM usage_jobs"),
                             {"minutes": 3, "workflow": None, "job_name": None, "labels": None})
            DB(path)  # idempotent


class Route(test_server_paths.Base):
    def test_recommendations_route(self):
        for jid in range(1, 4):
            store(self.db, jid, 2)
        store(self.db, 9, 4, workflow=None)
        status, headers, body = self.request("GET", "/api/v1/recommendations")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        data = json.loads(body)
        self.assertEqual(data["recommendations"][0]["recommendation"], "pool")
        self.assertEqual(data["totals"]["saved_minutes"], 6)
        self.assertEqual(data["totals"]["unattributed_minutes"], 4)
        self.assertEqual(json.loads(self.request("GET", "/api/v1/recommendations?owner=bob")[2])["recommendations"], [])
        self.assertEqual(json.loads(self.request("GET", "/api/v1/recommendations?days=7")[2])["window"]["days"], 7)

    def test_bad_days_is_400_and_foreign_host_403(self):
        for q in ("days=-1", "days=x", "days=999"):
            self.assertEqual(self.request("GET", f"/api/v1/recommendations?{q}")[0], 400, q)
        self.assertEqual(self.request("GET", "/api/v1/recommendations", headers={"Host": "evil.example"})[0], 403)

    def test_comparison_route(self):
        for jid in range(1, 4):
            store(self.db, jid, 2)
        status, headers, body = self.request("GET", "/api/v1/comparison")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertEqual(json.loads(body)["totals"]["hosted_runs"], 3)
        self.assertEqual(json.loads(self.request("GET", "/api/v1/comparison?days=7")[2])["window"]["days"], 7)
        self.assertEqual(json.loads(self.request("GET", "/api/v1/comparison?owner=bob")[2])["jobs"], [])
        for q in ("days=-1", "days=x", "days=999"):
            self.assertEqual(self.request("GET", f"/api/v1/comparison?{q}")[0], 400, q)
        self.assertEqual(self.request("GET", "/api/v1/comparison", headers={"Host": "evil.example"})[0], 403)


class Command(test_cli.CLITestCase):
    def test_recommend_prints_table_totals_and_advice_note(self):
        db = self.db()
        db.x("INSERT INTO owners(login, allowance_minutes, remaining) VALUES('acme', 2000, 512.5)")
        db.x("INSERT INTO repos(full_name, owner, name, private) VALUES('acme/api','acme','api',1)")
        now = time.time()
        for jid in range(1, 4):
            store(db, jid, 3, owner="acme", repo="acme/api", completed=now - 60)
        store(db, 4, 50, owner="acme", repo="acme/api", job_name="build", kind="macos", completed=now - 60)
        code, out, _ = self.run_cli("recommend", "--days", "7")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"acme/api\s+CI\s+lint\s+3\s+3\s+linux\s+pool\s+9")
        self.assertRegex(out, r"acme/api\s+CI\s+build\s+1\s+50\s+macos\s+keep hosted")
        self.assertIn("last 7 days: moving 1 job(s) to the pool would save about 9 hosted minutes ($0.05)", out)
        self.assertIn("acme: 512 of 2000 hosted minutes left", out)
        self.assertIn("Advice only", out)

    def test_recommend_rejects_bad_days(self):
        code, _, _ = self.run_cli("recommend", "--days", "-3")
        self.assertIn("days must be", str(code))

    def test_recommend_with_no_history(self):
        code, out, _ = self.run_cli("recommend")
        self.assertEqual(code, 0)
        self.assertIn("(none)", out)
        self.assertIn("month to date", out)


if __name__ == "__main__":
    unittest.main()
