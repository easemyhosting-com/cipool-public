"""SIMULATED: ledger pagination and scan edge cases with a scripted GitHub request boundary."""
import datetime, sqlite3, unittest

from cipool.db import DB
from cipool.github import GHError
from cipool.usage import Ledger, RequestBudget, month_start
from test_cipool import NOW, add_repo


class ScriptedGH:
    """Answers ledger GETs from a callable; records every path."""
    def __init__(self, answer):
        self.answer, self.paths = answer, []

    def request(self, owner, method, path, **_):
        self.paths.append(path)
        return 200, self.answer(path)


def collection(key, items, total=None):
    return {key: items, "total_count": len(items) if total is None else total}


class Pages(unittest.TestCase):
    def drive(self, *pages, key="jobs"):
        gen = Ledger._pages("/x?a=1", key)
        next(gen)
        for page in pages:
            gen.send(page)

    def test_invalid_collection_rejected(self):
        for bad in (None, {"jobs": "x", "total_count": 1}, {"jobs": [], "total_count": -1},
                    {"jobs": [], "total_count": True}):
            with self.assertRaisesRegex(GHError, "invalid GitHub collection"):
                self.drive(bad)

    def test_total_changing_between_pages_rejected(self):
        first = collection("jobs", [{"id": i} for i in range(100)], total=150)
        with self.assertRaisesRegex(GHError, "changed during pagination"):
            self.drive(first, collection("jobs", [{"id": 500}], total=151))

    def test_duplicate_or_malformed_items_rejected(self):
        for batch in ([{"id": 1}, {"id": 1}], [{"id": "1"}], ["x"]):
            with self.assertRaisesRegex(GHError, "duplicate"):
                self.drive(collection("jobs", batch, total=5))

    def test_short_page_before_total_is_incomplete(self):
        with self.assertRaisesRegex(GHError, "incomplete"):
            self.drive(collection("jobs", [{"id": 1}], total=5))

    def test_multi_page_collection_requests_next_page(self):
        gen = Ledger._pages("/x?a=1", "jobs")
        self.assertTrue(next(gen).endswith("page=1"))
        self.assertTrue(gen.send(collection("jobs", [{"id": i} for i in range(100)], total=101)).endswith("page=2"))
        with self.assertRaises(StopIteration) as done:
            gen.send(collection("jobs", [{"id": 100}], total=101))
        self.assertEqual(len(done.exception.value), 101)


class ScanPaths(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.addCleanup(self.db._mem.close)
        self.db.x("INSERT INTO owners(login) VALUES('alice')")
        add_repo(self.db, "alice/r")
        self.now = NOW

    def ledger(self, answer):
        gh = ScriptedGH(answer)
        return Ledger(self.db, gh, {"router_interval_s": 600}, lambda: self.now), gh

    def test_single_second_window_over_limit_is_error(self):
        led, _ = self.ledger(None)
        gen = led._scan_window("alice", "alice/r", 5, 5)
        next(gen)
        with self.assertRaisesRegex(GHError, "one second"):
            gen.send(collection("workflow_runs", [], total=1000))

    def test_deleted_run_jobs_404_drops_pending_scan(self):
        run = {"id": 7, "run_attempt": 1, "status": "completed"}

        def answer(path):
            if "/jobs?" in path:
                raise GHError(404)
            return collection("workflow_runs", [run])
        led, _ = self.ledger(answer)
        self.assertIsNone(led.sync("alice", RequestBudget({})))
        self.assertIsNone(led.pending_cutoff("alice"))

    def test_other_errors_keep_pending_scan_for_next_cycle(self):
        failures = [GHError(502)]

        def answer(path):
            if failures:
                raise failures.pop()
            return collection("workflow_runs", [])
        led, gh = self.ledger(answer)
        self.assertIsNone(led.sync("alice", RequestBudget({})))
        self.assertEqual(led.pending_cutoff("alice"), int(NOW))

        result = led.sync("alice", RequestBudget({}))
        self.assertIsNotNone(result, "the next cycle retries the failed listing and finishes")
        self.assertEqual(result.cutoff, int(NOW))
        self.assertEqual(gh.paths, [gh.paths[0]] * 2)

    def test_database_error_during_ingestion_restarts_the_scan(self):
        start = datetime.datetime.fromtimestamp(month_start(NOW) + 3600, datetime.timezone.utc)
        iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        run = {"id": 9, "run_attempt": 1, "status": "completed"}
        done = {"id": 1, "status": "completed", "labels": ["ubuntu-latest"], "started_at": iso(start),
                "completed_at": iso(start + datetime.timedelta(seconds=90))}

        def answer(path):
            return collection("jobs", [done]) if "/jobs?" in path else collection("workflow_runs", [run])
        led, gh = self.ledger(answer)
        write, locked = self.db.x, [True]

        def x(sql, args=()):
            if "INSERT INTO usage_jobs" in sql and locked:
                locked.pop()
                raise sqlite3.OperationalError("database is locked")
            return write(sql, args)
        self.db.x = x
        with self.assertRaises(sqlite3.OperationalError):
            led.sync("alice", RequestBudget({}))
        self.assertIsNone(led.pending_cutoff("alice"), "a dead page cursor must not be resumed")

        result = led.sync("alice", RequestBudget({}))
        self.assertIsNotNone(result)
        self.assertEqual(sum("/jobs?" in p for p in gh.paths), 2)
        self.assertEqual(led.summary("alice")["hosted_jobs"], 1)

    def test_repo_scope_change_during_scan_discards_result(self):
        def answer(path):
            add_repo(self.db, "alice/new")  # opted in while the listing was in flight
            return collection("workflow_runs", [])
        led, _ = self.ledger(answer)
        self.assertIsNone(led.sync("alice", RequestBudget({})))
        self.assertIsNone(led.pending_cutoff("alice"))

    def test_month_rollover_during_scan_discards_result(self):
        def answer(path):
            self.now = month_start(NOW) + 40 * 86400
            return collection("workflow_runs", [])
        led, _ = self.ledger(answer)
        self.assertIsNone(led.sync("alice", RequestBudget({})))

    def test_completed_run_with_unfinished_job_is_not_marked_done(self):
        led, _ = self.ledger(None)
        run = {"id": 9, "run_attempt": 1, "status": "completed"}
        jobs = [{"id": 1, "status": "completed", "labels": ["ubuntu-latest"], "started_at": "2027-01-15T08:00:00Z",
                 "completed_at": "2027-01-15T08:01:30Z"}, {"id": 2, "status": "in_progress", "labels": []}]
        with self.assertRaisesRegex(GHError, "changed while collecting"):
            led._ingest_run("alice", "alice/r", run, jobs)
        self.assertIsNone(self.db.one("SELECT * FROM usage_runs"))
        self.assertEqual(self.db.one("SELECT minutes FROM usage_jobs WHERE job_id=1")["minutes"], 2)


if __name__ == "__main__":
    unittest.main()
