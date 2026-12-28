import contextlib, datetime, io, unittest
from types import SimpleNamespace

from cipool.cli import cmd_sizing

from cipool import sizing
from test_cipool import NOW, add_machine, add_repo, make_engine

MIB = 1024 * 1024


def run(job="test", arch="x64", workspace="disk", peak=None, **extra):
    """One finished pool job as sizing.figures() returns it."""
    return {"repo": "alice/app", "workflow": "CI", "job": job, "arch": arch, "workspace": workspace,
            "conclusion": "success", "completed_at": NOW, "measured": peak is not None,
            "duration_s": 100.0, "queue_s": 10.0, "memory_peak": peak, "memory_limit": 3072 * MIB,
            "memory_shmem": None, "oom_kills": 0 if peak is not None else None, "cpu_usec": None,
            "throttled_usec": None, "cpu_limit_milli": None, "working_peak_mib": None, "start_s": None,
            "setup_s": None, "checkout_s": None, "cache_s": None, "containers_s": None, **extra}


class Summarize(unittest.TestCase):
    def test_groups_stay_apart_by_job_architecture_and_workspace(self):
        rows = [run(peak=100 * MIB), run(job="test (1)", peak=100 * MIB), run(arch="arm64", peak=100 * MIB),
                run(workspace="memory", peak=100 * MIB), run(peak=300 * MIB)]
        groups = sizing.summarize(rows)
        keys = sorted((g["job"], g["arch"], g["workspace"], g["runs"]) for g in groups)
        self.assertEqual(keys, [("test", "arm64", "disk", 1), ("test", "x64", "disk", 2), ("test", "x64", "memory", 1),
                                ("test (1)", "x64", "disk", 1)])

    def test_median_95th_percentile_and_sample_count(self):
        rows = [run(peak=p * MIB, duration_s=d) for p, d in ((100, 60), (200, 120), (300, 180), (400, 240), (500, 300))]
        g = sizing.summarize(rows)[0]
        self.assertEqual(g["figures"]["peak_mib"], {"samples": 5, "p50": 300, "p95": 480, "max": 500})
        self.assertEqual(g["figures"]["duration_s"]["p50"], 180)

    def test_missing_is_not_measured_never_zero(self):
        g = sizing.summarize([run(), run(peak=200 * MIB)])[0]
        self.assertEqual((g["runs"], g["measured"], g["not_reported"]), (2, 1, 1))
        self.assertEqual(g["figures"]["peak_mib"]["samples"], 1)
        self.assertIsNone(g["figures"]["working_mib"])
        self.assertIsNone(g["figures"]["cpu_s"])
        empty = sizing.summarize([run()])[0]
        self.assertIsNone(empty["figures"]["peak_mib"])
        self.assertEqual((empty["oom_runs"], empty["near_limit_runs"]), (None, None))

    def test_cpu_cores_throttling_and_kills(self):
        rows = [run(peak=100 * MIB, cpu_usec=150_000_000, throttled_usec=25_000_000, duration_s=100.0),
                run(peak=3072 * MIB, oom_kills=2, cpu_usec=50_000_000, throttled_usec=0, duration_s=100.0)]
        g = sizing.summarize(rows)[0]
        self.assertEqual(g["figures"]["avg_cores"]["max"], 1.5)
        self.assertEqual(g["figures"]["throttled_pct"]["max"], 25.0)
        self.assertEqual((g["oom_runs"], g["near_limit_runs"]), (1, 1))

    def test_swap_memory_stalls_and_limit_hits(self):
        rows = [run(peak=100 * MIB, swap_peak=64 * MIB, memory_stall_usec=12_500_000, memory_limit_hits=3),
                run(peak=100 * MIB, swap_peak=0, memory_stall_usec=0, memory_limit_hits=0), run(peak=100 * MIB)]
        figures = sizing.summarize(rows)[0]["figures"]
        self.assertEqual(figures["swap_mib"], {"samples": 2, "p50": 32, "p95": 60.8, "max": 64})
        self.assertEqual((figures["memory_stall_pct"]["max"], figures["memory_stall_pct"]["samples"]), (12.5, 2))
        self.assertEqual((figures["limit_hits"]["max"], figures["limit_hits"]["samples"]), (3, 2))

    def test_a_limit_of_zero_means_no_limit(self):
        g = sizing.summarize([run(peak=3000 * MIB, memory_limit=0)])[0]
        self.assertEqual((g["near_limit_runs"], g["limit_mib"]), (0, 0))

    def test_a_partial_usage_line_leaves_out_what_it_lacks(self):
        # An older kernel has no memory.peak; the line then has no peak, and a counter it cannot read is left out.
        g = sizing.summarize([run(peak=None, measured=True, cpu_usec=1_000_000, memory_limit=None, oom_kills=None)])[0]
        self.assertEqual((g["measured"], g["oom_runs"], g["near_limit_runs"], g["limit_mib"]), (1, None, None, None))


class FromTheDatabase(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, _ = make_engine()
        self.addCleanup(self.db._mem.close)
        add_repo(self.db, "alice/app")
        add_repo(self.db, "bob/other")
        add_machine(self.db, "m1")
        self.db.x("UPDATE machines SET arch='x64'")

    def job(self, jid, repo, runner, conclusion="success", **figures):
        self.db.x("""INSERT INTO jobs(id,run_id,repo,workflow,job_name,labels,status,conclusion,runner_name,
                     created_at,started_at,completed_at,setup_seconds,checkout_seconds)
                     VALUES(?,1,?,'CI','test','[]','completed',?,?,?,?,?,4,7)""",
                  (jid, repo, conclusion, runner, NOW - 300, NOW - 200, NOW - 100))
        # No job_started_at: CIPool clears it when the job completes.
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,'gone',?)",
                  (runner, "m1", repo, NOW - 230))
        if figures:
            cols = ",".join(figures)
            self.db.x(f"""INSERT INTO runner_measurements(runner,repo,machine,arch,workspace,ended_at,{cols})
                          VALUES(?,?,'m1','x64','disk',?,{','.join('?' * len(figures))})""",
                      (runner, repo, NOW - 99, *figures.values()))

    def test_joins_measurements_to_their_own_repository_only(self):
        self.job(1, "alice/app", "cipool-m1-a", memory_peak=200 * MIB, cpu_usec=50_000_000, swap_peak=8 * MIB,
                 memory_stall_usec=1_000_000, memory_limit_hits=2)
        self.job(2, "alice/app", "cipool-m1-b")
        # Another repository's runner of the same name must not be joined to alice's job.
        self.db.x("""INSERT INTO runner_measurements(runner,repo,machine,arch,workspace,ended_at,memory_peak)
                     VALUES('cipool-m1-b','bob/other','m1','x64','disk',?,?)""", (NOW, 999 * MIB))
        result = self.e.sizing(days=7)
        [g] = result["jobs"]
        self.assertEqual((g["repo"], g["runs"], g["measured"], g["not_reported"]), ("alice/app", 2, 1, 1))
        self.assertEqual(g["figures"]["peak_mib"]["max"], 200)
        self.assertEqual([g["figures"][f]["max"] for f in ("swap_mib", "memory_stall_pct", "limit_hits")], [8, 1.0, 2])
        self.assertEqual(g["figures"]["queue_s"]["p50"], 100)
        self.assertEqual(g["figures"]["start_s"]["p50"], 30)
        self.assertEqual((g["figures"]["setup_s"]["p50"], g["figures"]["checkout_s"]["p50"]), (4, 7))
        self.assertIsNone(g["figures"]["cache_s"])
        self.assertEqual(result["window"]["days"], 7)

    def test_hosted_jobs_and_unfinished_jobs_are_left_out(self):
        self.job(1, "alice/app", "GitHub Actions 12")
        self.db.x("DELETE FROM runners WHERE name='GitHub Actions 12'")  # hosted: CIPool never started it
        self.job(2, "alice/app", "cipool-m1-a", memory_peak=MIB)
        self.db.x("UPDATE jobs SET status='in_progress' WHERE id=2")
        self.assertEqual(self.e.sizing(days=7)["jobs"], [])

    def test_runner_start_survives_a_job_that_finishes_the_usual_way(self):
        def at(seconds):
            return datetime.datetime.fromtimestamp(NOW + seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-m1-z','m1','alice/app','busy',?)",
                  (NOW - 245,))
        run_ = {"id": 1, "name": "CI", "event": "push", "head_repository": {"full_name": "alice/app"}}
        job = {"id": 9, "name": "test", "status": "in_progress", "labels": [], "runner_name": "cipool-m1-z",
               "created_at": at(-300), "started_at": at(-200)}
        self.e._upsert_job("alice/app", run_, job)
        self.e._upsert_job("alice/app", run_, {**job, "status": "completed", "conclusion": "success",
                                               "completed_at": at(-100)})
        (group,) = self.e.sizing(days=7)["jobs"]
        self.assertEqual((group["figures"]["start_s"]["p50"], group["figures"]["duration_s"]["p50"]), (45, 100))

    def test_step_times_are_kept_when_the_job_finishes(self):
        run_ = {"id": 1, "name": "CI", "event": "push", "head_repository": {"full_name": "alice/app"}}
        step = {"name": "Run actions/checkout@v5", "started_at": "2026-01-01T00:00:00Z",
                "completed_at": "2026-01-01T00:00:06Z"}
        job = {"id": 9, "name": "test", "status": "in_progress", "labels": [], "steps": [step]}
        self.e._upsert_job("alice/app", run_, job)
        self.assertIsNone(self.db.one("SELECT checkout_seconds FROM jobs WHERE id=9")["checkout_seconds"])
        self.e._upsert_job("alice/app", run_, {**job, "status": "completed", "conclusion": "success"})
        row = self.db.one("SELECT checkout_seconds, cache_seconds FROM jobs WHERE id=9")
        self.assertEqual((row["checkout_seconds"], row["cache_seconds"]), (6, None))

    def test_cli_prints_figures_and_not_measured(self):
        self.job(1, "alice/app", "cipool-m1-a", memory_peak=200 * MIB, memory_limit=3072 * MIB, cpu_usec=50_000_000)
        self.job(2, "alice/app", "cipool-m1-b")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_sizing(self.e, SimpleNamespace(owner=None, days=30))
        text = out.getvalue()
        self.assertIn("alice/app", text)
        self.assertIn("200/200/200 (1)", text)  # peak MiB p50/p95/max and the runs that reported it
        self.assertIn("1 of 2", text)  # measured runs
        self.assertIn("not measured", text)  # working memory was never sampled

    def test_owner_filter_and_days_are_checked(self):
        self.job(1, "alice/app", "cipool-m1-a", memory_peak=MIB)
        self.assertEqual(self.e.sizing(owner="bob", days=7)["jobs"], [])
        with self.assertRaises(ValueError):
            self.e.sizing(days=400)


class OldDatabase(unittest.TestCase):
    def test_a_database_from_before_sizing_gains_the_columns(self):
        import os, sqlite3, tempfile
        from cipool.db import DB
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            DB(path)._conn().close()
            with sqlite3.connect(path) as c:
                for table, column in (("jobs", "setup_seconds"), ("jobs", "containers_seconds"),
                                      ("jobs", "checkout_seconds"), ("jobs", "cache_seconds"),
                                      ("runners", "working_peak_mib")):
                    c.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            db = DB(path)
            self.assertIn("working_peak_mib", {r["name"] for r in db.q("PRAGMA table_info(runners)")})
            self.assertIn("cache_seconds", {r["name"] for r in db.q("PRAGMA table_info(jobs)")})


class StepTimes(unittest.TestCase):
    def step(self, name, start, end):
        return {"name": name, "started_at": f"2026-01-01T00:00:{start:02d}Z", "completed_at": f"2026-01-01T00:00:{end:02d}Z"}

    def test_named_steps_by_kind(self):
        steps = [self.step("Set up job", 0, 3), self.step("Initialize containers", 3, 13),
                 self.step("Run actions/checkout@v5", 13, 20), self.step("Restore cache", 20, 22),
                 self.step("Run actions/cache@v4", 22, 25), self.step("Build", 25, 55),
                 self.step("Post Run actions/checkout@v5", 55, 56)]
        self.assertEqual(sizing.step_seconds(steps),
                         {"setup_seconds": 3, "containers_seconds": 10, "checkout_seconds": 8, "cache_seconds": 5})

    def test_unknown_or_broken_steps_are_not_measured(self):
        self.assertEqual(sizing.step_seconds(None), {})
        self.assertEqual(sizing.step_seconds([{"name": "Set up job", "started_at": None}, "x", {"name": 5}]), {})
        self.assertEqual(sizing.step_seconds([self.step("Build", 0, 9)]), {})


if __name__ == "__main__":
    unittest.main()
