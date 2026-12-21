"""The controller's own CPU and memory figures. SIMULATED: synthetic timings and an in-memory or temporary store."""
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from cipool import cli, selfstats, telemetry
from cipool.db import DB
from cipool.engine import Service
from test_cipool import make_engine


class LoopStatsTests(unittest.TestCase):
    def test_percentiles_maximum_and_rolling_window(self):
        stats = selfstats.LoopStats(window=4)
        for wall in (1.0, 2.0, 3.0, 4.0):
            stats.record("tick", wall, wall / 10)
        tick = stats.summary()["tick"]
        self.assertEqual((tick["cycles"], tick["last_s"], tick["p50_s"], tick["max_s"]), (4, 4.0, 2.5, 4.0))
        self.assertEqual(tick["p95_s"], 3.85)
        self.assertEqual(tick["last_cpu_s"], 0.4)
        # Older cycles leave the window, but the count and the maximum cover every cycle.
        for wall in (0.5, 0.5, 0.5, 0.5):
            stats.record("tick", wall, 0.01)
        tick = stats.summary()["tick"]
        self.assertEqual((tick["cycles"], tick["p95_s"], tick["max_s"], tick["p95_cpu_s"]), (8, 0.5, 4.0, 0.01))

    def test_loops_are_kept_apart(self):
        stats = selfstats.LoopStats()
        stats.record("tick", 0.2, 0.1)
        stats.record("router", 30.0, 2.0)
        self.assertEqual(set(stats.summary()), {"tick", "router"})
        self.assertEqual(stats.summary()["router"]["max_s"], 30.0)


class ProcessStatsTests(unittest.TestCase):
    def test_process_figures(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"x" * 1024 * 1024)
            f.flush()
            data = selfstats.process_stats(f.name, started_at=100.0, now=lambda: 200.0, cpu=lambda: 5.0)
        self.assertEqual(data["cpu_seconds"], 5.0)
        self.assertEqual(data["cpu_percent_since_start"], 5.0)
        self.assertEqual(data["uptime_s"], 100)
        self.assertEqual(data["db_mib"], 1.0)
        self.assertGreater(data["peak_rss_mib"], 1)
        self.assertGreaterEqual(data["threads"], 1)
        if os.path.exists("/proc/self/statm"):
            self.assertGreater(data["rss_mib"], 1)
            self.assertLessEqual(data["rss_mib"], data["peak_rss_mib"] + 1)

    def test_cpu_percent_covers_only_the_time_since_the_engine_started(self):
        # 10 s of CPU before the engine started (imports, setup), then 6 s over the next 60 s: 10 %, not 26.7 %.
        data = selfstats.process_stats(":memory:", started_at=100.0, started_cpu=10.0, now=lambda: 160.0,
                                       cpu=lambda: 16.0)
        self.assertEqual((data["cpu_seconds"], data["cpu_percent_since_start"]), (16.0, 10.0))

    def test_a_wall_clock_change_does_not_skew_the_figures(self):
        """Elapsed time comes from the monotonic clock the engine recorded, not the wall clock."""
        e, _db, _gh, _sh = make_engine()
        e.started_cpu = time.process_time()
        with mock.patch("time.time", return_value=0.0):  # the wall clock jumps back to 1970
            data = selfstats.snapshot(e)
        self.assertLess(data["cpu_percent_since_start"], 1000)
        self.assertGreaterEqual(data["uptime_s"], 0)
        self.assertEqual(selfstats.process_stats.__defaults__[1], time.monotonic)

    def test_memory_store_has_no_file_size(self):
        self.assertIsNone(selfstats.process_stats(":memory:", started_at=0)["db_mib"])


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)

    def test_snapshot_reports_nothing_until_the_service_publishes(self):
        self.assertIsNone(self.e.snapshot()["controller"])

    def test_published_figures_reach_the_snapshot_with_their_age(self):
        self.e.loop_stats.record("tick", 0.25, 0.05)
        data = selfstats.publish(self.e)
        self.assertEqual(json.loads(self.db.get(selfstats.KEY))["loops"]["tick"]["last_s"], 0.25)
        with mock.patch.object(self.e, "now", return_value=data["written_at"] + 42):
            controller = self.e.snapshot()["controller"]
        self.assertEqual(controller["age_s"], 42)
        self.assertEqual(controller["loops"]["tick"]["cycles"], 1)
        self.assertEqual(telemetry.CONTROLLER_THREADS._value.get(), data["threads"])

    def test_unreadable_value_is_ignored(self):
        self.db.put(selfstats.KEY, "{not json")
        self.assertIsNone(selfstats.read(self.db, 0))

    def test_summary_line(self):
        line = selfstats.summary_line({"rss_mib": 80.5, "peak_rss_mib": 90.0, "cpu_percent_since_start": 1.5,
                                       "threads": 9, "db_mib": 12.0,
                                       "loops": {"tick": {"p95_s": 0.4, "p95_cpu_s": 0.1, "cycles": 3}}})
        self.assertEqual(line, "cipool stats: rss 80.5 MiB (peak 90.0) · cpu 1.5% since start · threads 9 · "
                               "db 12.0 MiB · tick p95 0.4s cpu 0.1s (3 cycles)")


class ServiceMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        self.svc = Service(self.e)

    def run_once(self, fn):
        with mock.patch.object(self.svc.stop_ev, "wait", return_value=True), \
                mock.patch.object(self.svc.stop_ev, "is_set", side_effect=[False, True]):
            self.svc._loop("tick", fn, 15)

    def test_a_cycle_records_wall_and_cpu_time(self):
        def burn():
            deadline = time.thread_time() + 0.05
            while time.thread_time() < deadline:
                pass
        before = telemetry.LOOP_CPU.labels(loop="tick")._sum.get()
        self.run_once(burn)
        tick = self.e.loop_stats.summary()["tick"]
        self.assertEqual(tick["cycles"], 1)
        self.assertGreaterEqual(tick["last_cpu_s"], 0.04)
        self.assertGreaterEqual(tick["last_s"], tick["last_cpu_s"] - 0.01)
        self.assertGreater(telemetry.LOOP_CPU.labels(loop="tick")._sum.get(), before)

    def test_a_failed_cycle_is_measured_too(self):
        def fail():
            time.sleep(0.02)
            raise RuntimeError("boom")
        with mock.patch("cipool.engine._log_failure"):
            self.run_once(fail)
        tick = self.e.loop_stats.summary()["tick"]
        self.assertGreaterEqual(tick["last_s"], 0.015)
        self.assertLess(tick["last_cpu_s"], tick["last_s"], "sleeping is wall time, not CPU time")

    def test_watchdog_publishes_about_once_a_minute_and_logs_hourly(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.svc._publish_stats(1000.0)
            first = self.db.get(selfstats.KEY)
            self.svc._publish_stats(1030.0)  # too soon
            self.assertEqual(self.db.get(selfstats.KEY), first)
            self.svc._stats_logged = 1000.0 - selfstats.LOG_EVERY_S
            self.svc._publish_stats(1061.0)
        self.assertIsNotNone(first)
        self.assertIn("cipool stats: rss", err.getvalue())
        self.assertEqual(err.getvalue().count("cipool stats"), 1)

    def test_the_watchdog_never_waits_on_a_stats_write(self):
        """Publishing writes to the database, which a hung cycle may hold. It runs on its own thread, so the watchdog
        still restarts the service."""
        exited, release = [], threading.Event()
        self.addCleanup(release.set)
        svc = Service(self.e, hang_limit_s=1, watch_every_s=0.01, exit=exited.append)
        svc.cycle_started["tick"] = self.e.now() - 10  # a hung cycle that holds the database
        with mock.patch.object(selfstats, "publish", side_effect=lambda engine: release.wait(5)):
            watchdog = threading.Thread(target=svc._watch, daemon=True)
            watchdog.start()
            watchdog.join(1)
        self.assertEqual(exited, [3], "the watchdog waited on a blocked stats write")

    def test_service_starts_a_stats_thread_that_publishes_at_once(self):
        published = []
        with mock.patch.object(self.svc, "_loop"), mock.patch.object(self.svc, "_watch"), \
                mock.patch.object(selfstats, "publish", side_effect=lambda e: published.append(1) or {}), \
                mock.patch("cipool.kubernetes.sync_workers"):
            self.svc.start()
            try:
                self.assertIn("controller-stats", [t.name for t in self.svc.threads])
                for _ in range(200):
                    if published:
                        break
                    time.sleep(0.01)
            finally:
                self.svc.stop()
        self.assertTrue(published)

    def test_a_publish_failure_never_stops_the_watchdog(self):
        with mock.patch.object(selfstats, "publish", side_effect=OSError("disk full")), \
                mock.patch("cipool.engine._log_failure") as logged:
            self.svc._publish_stats(5000.0)
        logged.assert_called_once()


class StatusOutputTests(unittest.TestCase):
    def render(self, controller):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._print_controller(controller)
        return out.getvalue()

    def test_no_figures_yet(self):
        self.assertIn("controller: no figures yet", self.render(None))

    def test_figures_and_loop_table(self):
        out = self.render({"age_s": 12, "rss_mib": 81.2, "peak_rss_mib": 96.0, "cpu_percent_since_start": 2.4,
                           "threads": 11, "db_mib": None,
                           "loops": {"tick": {"cycles": 40, "last_s": 0.31, "p50_s": 0.28, "p95_s": 0.9, "max_s": 2.1,
                                              "last_cpu_s": 0.12, "p95_cpu_s": 0.4},
                                     "router": {"cycles": 1, "last_s": 31.0, "p50_s": 31.0, "p95_s": 31.0,
                                                "max_s": 31.0, "last_cpu_s": None, "p95_cpu_s": None}}})
        self.assertIn("controller (published 12s ago): rss 81.2 MiB, peak 96.0 MiB, cpu 2.4% since start, "
                      "threads 11, db ?", out)
        self.assertRegex(out, r"loop\s+cycles\s+last s\s+p50 s\s+p95 s\s+max s\s+last cpu s\s+p95 cpu s")
        self.assertRegex(out, r"router\s+1\s+31.0\s+31.0\s+31.0\s+31.0\s+-\s+-")
        self.assertRegex(out, r"tick\s+40\s+0.31\s+0.28\s+0.9\s+2.1\s+0.12\s+0.4")

    def test_status_command_reads_what_the_service_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cipool.db")
            db = DB(path)
            db.put(selfstats.KEY, json.dumps({"written_at": time.time(), "rss_mib": 50.0, "peak_rss_mib": 60.0,
                                              "cpu_percent_since_start": 1.0, "threads": 7, "db_mib": 0.1,
                                              "loops": {"tick": {"cycles": 2, "last_s": 0.1}}}))
            db.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, {"CIPOOL_HOME": tmp}):
                code = None
                try:
                    cli.main(["--db", path, "status"])
                except SystemExit as exit:
                    code = exit.code
            self.assertIn(code, (None, 0))
            self.assertIn("rss 50.0 MiB, peak 60.0 MiB", out.getvalue())
            self.assertRegex(out.getvalue(), r"tick\s+2\s+0.1")


if __name__ == "__main__":
    unittest.main()
