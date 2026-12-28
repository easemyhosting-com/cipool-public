"""SIMULATED: SQLite store paths on temporary files. No network, GitHub or Docker."""
from contextlib import closing
import fcntl, os, sqlite3, subprocess, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import db as dbmod
from cipool.db import DB


def columns(path, table):
    with closing(sqlite3.connect(path)) as c, c:
        return {row[1] for row in c.execute(f"PRAGMA table_info({table})")}


class DefaultHome(unittest.TestCase):
    def test_env_override_and_fallback(self):
        with mock.patch.dict(os.environ, {"CIPOOL_HOME": "/srv/cipool-test"}):
            self.assertEqual(dbmod.default_home(), "/srv/cipool-test")
        env = {k: v for k, v in os.environ.items() if k != "CIPOOL_HOME"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("os.path.expanduser", return_value="/srv/tester"):
            self.assertEqual(dbmod.default_home(), "/srv/tester/.local/share/cipool")

    def test_no_path_uses_default_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "nested")
            old_umask = os.umask(0o022)
            try:
                with mock.patch.dict(os.environ, {"CIPOOL_HOME": home}):
                    d = DB()
            finally:
                os.umask(old_umask)
            self.assertEqual(os.stat(home).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(d.path).st_mode & 0o777, 0o600)
            self.assertEqual(d.path, os.path.realpath(os.path.join(tmp, "nested", "cipool.db")))
            self.assertTrue(os.path.exists(d.path))

    def test_new_database_and_wal_sidecars_are_private_under_normal_umask(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cipool.db")
            old_umask = os.umask(0o022)
            try:
                DB(path)
                connection = sqlite3.connect(path)
                connection.execute("CREATE TABLE private_state(value TEXT)")
                connection.execute("INSERT INTO private_state VALUES('state')")
                connection.commit()
                try:
                    for suffix in ("", "-wal", "-shm"):
                        self.assertEqual(os.stat(path + suffix).st_mode & 0o777, 0o600, suffix)
                finally:
                    connection.close()
            finally:
                os.umask(old_umask)

    def test_existing_state_directory_stays_accessible_to_its_configured_group(self):
        with tempfile.TemporaryDirectory() as home:
            os.chmod(home, 0o770)
            with mock.patch.dict(os.environ, {"CIPOOL_HOME": home}):
                db = DB()
            with db.operation("dispatch") as acquired:
                self.assertTrue(acquired)
            self.assertEqual(os.stat(home).st_mode & 0o777, 0o770)
            self.assertEqual(os.stat(db.path).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(f"{db.path}.dispatch.lock").st_mode & 0o777, 0o600)

    def test_existing_database_permissions_are_not_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "existing.db")
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("CREATE TABLE existing(value TEXT)")
            os.chmod(path, 0o640)
            DB(path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)


class FileBacked(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "store", "cipool.db")

    def test_migration_adds_missing_columns_to_old_schema(self):
        os.makedirs(os.path.dirname(self.path))
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE repos(full_name TEXT PRIMARY KEY, owner TEXT)")
            c.execute("CREATE TABLE runners(name TEXT PRIMARY KEY)")
            c.execute("INSERT INTO repos VALUES('alice/app','alice')")
        DB(self.path)
        self.assertTrue({"workflow_verified", "jobs_checked_at", "accessible", "github_id"} <= columns(self.path, "repos"))
        self.assertIn("labels", columns(self.path, "runners"))
        with closing(sqlite3.connect(self.path)) as c, c:
            # Older versions kept repositories that left the account; rows wait for discovery to confirm them.
            self.assertEqual(c.execute("SELECT accessible, workflow_verified FROM repos").fetchone(), (0, 0))
            c.execute("UPDATE repos SET accessible=1")  # discovery saw it
        DB(self.path)  # idempotent: second open adds nothing and does not fail
        with closing(sqlite3.connect(self.path)) as c, c:
            self.assertEqual(c.execute("SELECT accessible FROM repos").fetchone(), (1,), "a later open keeps the flag")
        self.assertIn("labels", columns(self.path, "runners"))

    def test_failed_migration_rolls_back_earlier_alters(self):
        os.makedirs(os.path.dirname(self.path))
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE repos(full_name TEXT PRIMARY KEY, owner TEXT)")
            c.execute("CREATE TABLE base(name TEXT)")
            c.execute("CREATE VIEW runners AS SELECT name FROM base")  # ALTER on a view fails
        with self.assertRaises(sqlite3.OperationalError):
            DB(self.path)
        self.assertNotIn("accessible", columns(self.path, "repos"), "repos ALTER must be rolled back")

    def test_legacy_database_installs_ledger_cache_invalidation(self):
        os.makedirs(os.path.dirname(self.path))
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE repos(full_name TEXT PRIMARY KEY, owner TEXT, private INTEGER)")
            c.execute("INSERT INTO repos VALUES('alice/app','alice',1)")
        db = DB(self.path)
        self.assertEqual(db.q("SELECT * FROM usage_frozen_history"), [])
        db.x("UPDATE repos SET accessible=1,github_id=1 WHERE full_name='alice/app'")
        for owner in ("alice", "bob"):
            db.x("INSERT INTO usage_frozen_history(owner,month) VALUES(?,0)", (owner,))

        reopened = DB(self.path)
        reopened.x("UPDATE repos SET private=1,accessible=1,github_id=1 WHERE full_name='alice/app'")
        self.assertEqual(len(reopened.q("SELECT owner FROM usage_frozen_history")), 2)
        reopened.x("UPDATE repos SET github_id=2 WHERE full_name='alice/app'")
        self.assertEqual(reopened.q("SELECT owner FROM usage_frozen_history"), [{"owner": "bob"}])

    def test_older_measurements_gain_the_memory_signals_as_missing(self):
        os.makedirs(os.path.dirname(self.path))
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("""CREATE TABLE runner_measurements(runner TEXT PRIMARY KEY, repo TEXT NOT NULL,
                         machine TEXT NOT NULL, arch TEXT NOT NULL, workspace TEXT NOT NULL, ended_at REAL NOT NULL,
                         memory_limit INTEGER, memory_peak INTEGER, memory_shmem INTEGER, oom_kills INTEGER,
                         cpu_limit_milli INTEGER, cpu_usec INTEGER, throttled_usec INTEGER)""")
            c.execute("INSERT INTO runner_measurements(runner,repo,machine,arch,workspace,ended_at,memory_peak)"
                      " VALUES('r1','alice/app','m1','x64','disk',1,5)")
        for _ in range(2):  # a second start changes nothing
            row = DB(self.path).one("SELECT * FROM runner_measurements")
            self.assertEqual((row["memory_peak"], row["memory_stall_usec"], row["memory_limit_hits"], row["swap_peak"]),
                             (5, None, None, None))

    def test_x_q_one_and_settings_on_file(self):
        d = DB(self.path)
        self.assertFalse(d.is_live())
        d.put("apply", 1)
        self.assertTrue(d.is_live())
        d.put("apply", "0")
        self.assertEqual(d.get("apply"), "0")
        self.assertEqual(d.get("missing", "dflt"), "dflt")
        self.assertEqual(d.x("UPDATE repos SET enabled=1 WHERE full_name='none/none'"), 0)
        self.assertIsNone(d.one("SELECT * FROM repos"))
        # Connections are closed per call: a second independent connection sees committed data.
        with closing(sqlite3.connect(self.path)) as c, c:
            self.assertEqual(c.execute("SELECT value FROM settings WHERE key='apply'").fetchone(), ("0",))

    def test_connection_is_closed_when_initialization_fails(self):
        d = DB(self.path)
        failing = mock.Mock()
        failing.execute.side_effect = sqlite3.OperationalError("database is locked")
        with mock.patch.object(dbmod.sqlite3, "connect", return_value=failing):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                d._conn()
        failing.close.assert_called_once_with()
        c = d._conn()  # after success the open connection is returned to the caller
        self.addCleanup(c.close)
        self.assertEqual(c.execute("SELECT 1").fetchone()[0], 1)

    def test_x_rolls_back_and_reraises(self):
        d = DB(self.path)
        d.x("INSERT INTO settings(key,value) VALUES('k','v')")
        with self.assertRaises(sqlite3.IntegrityError):
            d.x("INSERT INTO settings(key,value) VALUES('k','other')")
        self.assertEqual(d.get("k"), "v")
        mem = DB(":memory:")
        self.addCleanup(mem._mem.close)
        mem.x("INSERT INTO settings(key,value) VALUES('k','v')")
        with self.assertRaises(sqlite3.IntegrityError):
            mem.x("INSERT INTO settings(key,value) VALUES('k','other')")
        self.assertEqual(mem.get("k"), "v")
        mem.put("after", "ok")  # connection still usable after rollback
        self.assertEqual(mem.get("after"), "ok")

    def test_file_operation_lock_non_blocking_when_held(self):
        d = DB(self.path)
        with open(f"{d.path}.dispatch.lock", "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with d.operation("dispatch", blocking=False) as got:
                self.assertFalse(got)
            fcntl.flock(other, fcntl.LOCK_UN)
        with d.operation("dispatch", blocking=False) as got:
            self.assertTrue(got)


class MemoryOperation(unittest.TestCase):
    def test_non_blocking_when_held_does_not_release_others_lock(self):
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        with d.operation("router") as outer:
            self.assertTrue(outer)
            with d.operation("router", blocking=False) as inner:
                self.assertFalse(inner)
            self.assertTrue(d._operations["router"].locked(), "failed acquire must not release the holder's lock")
        self.assertFalse(d._operations["router"].locked())


class Alerts(unittest.TestCase):
    def setUp(self):
        self.d = DB(":memory:")
        self.addCleanup(self.d._mem.close)

    def test_notifier_failure_is_swallowed_and_alert_kept(self):
        def boom(*a):
            raise RuntimeError("ntfy down")
        self.assertTrue(self.d.raise_alert("machine_down", "m1", "x", notifier=boom))
        self.assertEqual(len(self.d.q("SELECT * FROM alerts WHERE resolved_at IS NULL")), 1)
        calls = []
        self.assertFalse(self.d.raise_alert("machine_down", "m1", "x", notifier=lambda *a: calls.append(a)))
        self.assertEqual(calls, [], "duplicate open alert does not notify")
        self.d.resolve_alert("machine_down", "m1")
        self.assertTrue(self.d.raise_alert("machine_down", "m1", "again", notifier=lambda *a: calls.append(a)))
        self.assertEqual(calls, [("machine_down", "m1", "again")])


    def test_writes_given_as_a_generator_commit_and_report_the_new_alert(self):
        self.d.x("INSERT INTO settings(key,value) VALUES('n','0')")
        writes = (("UPDATE settings SET value=? WHERE key='n'", (str(i),)) for i in (1,))
        calls = []
        self.assertTrue(self.d.raise_alert("spawn-failed", "m1", "x", notifier=lambda *a: calls.append(a),
                                           writes=writes))
        self.assertEqual(self.d.get("n"), "1")
        self.assertEqual(calls, [("spawn-failed", "m1", "x")])


class Atomic(unittest.TestCase):
    def check_rolls_back_ddl(self, d):
        # The intended failure, not an earlier one (at BEGIN, say), which would leave nothing to roll back.
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table: no_such_table"):
            d.atomic([("CREATE TABLE made_in_batch(x)", ()), ("INSERT INTO no_such_table VALUES(1)", ())])
        self.assertIsNone(d.one("SELECT name FROM sqlite_master WHERE name='made_in_batch'"),
                          "a statement before the failure survived the rollback")

    def test_a_failed_batch_rolls_back_ddl_in_memory(self):
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        self.check_rolls_back_ddl(d)

    def test_a_failed_batch_rolls_back_ddl_on_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.check_rolls_back_ddl(DB(os.path.join(tmp, "cipool.db")))

    def test_transaction_control_is_refused_before_anything_runs(self):
        # Fluffle review of 5a79bd9: a COMMIT inside the batch would commit the setting before the later failure.
        # Fluffle review of 752216c: SQLite runs "; COMMIT" as a COMMIT, so leading empty statements must not hide it,
        # and the INSERT before it must never run (checked with a trace callback, not only by the persisted state).
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        traced = []
        d._mem.set_trace_callback(traced.append)
        self.addCleanup(lambda: d._mem.set_trace_callback(None))  # holds d, whose finalizer closes the connection
        for control in ("COMMIT", "  end transaction", "-- note\nROLLBACK", "/* x */ SAVEPOINT s", "release s",
                        "BEGIN IMMEDIATE", "; COMMIT", " ;; -- x\n ; end", "/* a */;/* b */ rollback"):
            with self.subTest(control=control):
                traced.clear()
                with self.assertRaises(ValueError):
                    d.atomic([("INSERT INTO settings(key,value) VALUES('leak','1')", ()), (control, ()),
                              ("INSERT INTO no_such_table VALUES(1)", ())])
                self.assertEqual([t for t in traced if "leak" in t], [], "the INSERT ran before the refusal")
                self.assertIsNone(d.get("leak"), "part of the batch was committed")
        # Ordinary DDL and DML are still accepted and commit together.
        d.atomic([("CREATE TABLE made_in_batch(x)", ()), ("INSERT INTO made_in_batch VALUES(1)", ())])
        self.assertEqual(d.one("SELECT x FROM made_in_batch")["x"], 1)

    def test_transaction_control_after_a_byte_order_mark_is_refused(self):
        # Fluffle review of 6f734f6: SQLite treats a leading U+FEFF as whitespace and runs "\ufeffCOMMIT" as a COMMIT.
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        traced = []
        d._mem.set_trace_callback(traced.append)
        self.addCleanup(lambda: d._mem.set_trace_callback(None))
        for control in ("\ufeffCOMMIT", "\ufeff end", " \ufeff;ROLLBACK", "/* a */\ufeffSAVEPOINT s"):
            with self.subTest(control=control):
                traced.clear()
                with self.assertRaises(ValueError):
                    d.atomic([("INSERT INTO settings(key,value) VALUES('leak','1')", ()), (control, ()),
                              ("INSERT INTO no_such_table VALUES(1)", ())])
                self.assertEqual([t for t in traced if "leak" in t], [], "the INSERT ran before the refusal")
                self.assertIsNone(d.get("leak"), "part of the batch was committed")
        d.atomic([("\ufeffCREATE TABLE bom_batch(x)", ()), ("\ufeffINSERT INTO bom_batch VALUES(1)", ())])
        self.assertEqual(d.one("SELECT x FROM bom_batch")["x"], 1)

    def test_pathological_comment_input_is_scanned_in_linear_time(self):
        # CodeQL on PR #22 (6f734f6): the old regex's overlapping repetition backtracked exponentially on this input.
        # It is an unterminated block comment, so it holds no transaction control and is not refused.
        # Run in its own interpreter with a generous timeout: runaway backtracking never finishes, but a slow or
        # descheduled CI runner is not mistaken for it.
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        scan = ("import sys; sys.path.insert(0, sys.argv[1]); from cipool.db import DB\n"
                "assert DB._starts_with_transaction_control('/*' + '*//*' * 50000) is False\n")
        subprocess.run([sys.executable, "-c", scan, root], check=True, timeout=60)
        for text, control in (("/**/COMMIT", True), ("/*/ COMMIT */ select 1", False), ("-- x", False),
                              ("--x\nEND", True), ("/* open", False), ("SELECT 1; COMMIT", False), ("ENDS", False)):
            with self.subTest(text=text):
                self.assertIs(DB._starts_with_transaction_control(text), control)

    def test_statements_a_rollback_cannot_undo_are_refused_before_anything_runs(self):
        # Fluffle on bd52b0e: PRAGMA busy_timeout=0 in a batch that then failed left the timeout at zero.
        # CodeRabbit on 29b4be0: a validator that ran the INSERT and then refused would also leave nothing committed,
        # so a trace callback checks that SQLite never ran it. WITH ... SELECT is a query, not DML.
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        traced = []
        d._mem.set_trace_callback(traced.append)
        self.addCleanup(lambda: d._mem.set_trace_callback(None))  # holds d, whose finalizer closes the connection
        before = d.one("PRAGMA busy_timeout")
        for statement in ("PRAGMA busy_timeout=0", " /* x */ pragma foreign_keys=OFF", "ATTACH ':memory:' AS other",
                          "DETACH other", "VACUUM", "SELECT 1", "WITH c AS (SELECT 1) SELECT * FROM c",
                          "with recursive c(n) as (select 1 union all select n+1 from c where n<3) select n from c",
                          "WITH replace AS (SELECT 1) SELECT * FROM replace",
                          "WITH c(x) AS (VALUES (1)) VALUES (2)",
                          "WITH \"update\" AS (SELECT ')') /* ) INSERT */ SELECT 1"):
            with self.subTest(statement=statement):
                traced.clear()
                with self.assertRaises(ValueError):
                    d.atomic([("INSERT INTO settings(key,value) VALUES('leak','1')", ()), (statement, ()),
                              ("INSERT INTO no_such_table VALUES(1)", ())])
                self.assertEqual(traced, [], "a statement ran before the refusal")
                self.assertIsNone(d.get("leak"))
        self.assertEqual(d.one("PRAGMA busy_timeout"), before)
        # DML (with a leading WITH) and DDL are still accepted.
        counts = d.atomic([("CREATE TABLE t(x)", ()), ("WITH v(x) AS (VALUES (1)) INSERT INTO t SELECT x FROM v", ()),
                           ("REPLACE INTO t(x) VALUES(3)", ()), ("DELETE FROM t WHERE x=3", ()),
                           ("ALTER TABLE t ADD COLUMN y", ()), ("DROP TABLE t", ())])
        self.assertEqual(counts, [-1, 1, 1, 1, -1, -1])

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35, 0), "RETURNING needs SQLite 3.35 or newer")
    def test_returning_dml_is_accepted(self):
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        counts = d.atomic([("CREATE TABLE t(x)", ()), ("INSERT INTO t VALUES(1)", ()),
                           ("UPDATE t SET x=2 RETURNING x", ())])
        self.assertEqual(counts, [-1, 1, 1])

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35, 0), "RETURNING needs SQLite 3.35 or newer")
    def test_row_counts_include_returning_dml(self):
        # Fluffle review of 752216c: the driver reports rowcount 0 for UPDATE ... RETURNING until its rows are read.
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        d.x("INSERT INTO settings(key,value) VALUES('n','0')")
        counts = d.atomic([("UPDATE settings SET value='1' WHERE key='n' RETURNING value", ()),
                           ("INSERT INTO settings(key,value) VALUES('m','0')", ()),
                           ("UPDATE settings SET value='2' WHERE key='none'", ())])
        self.assertEqual(counts, [1, 1, 0])
        self.assertEqual(d.get("n"), "1")

    def test_with_prefixed_writes_report_the_rows_they_changed(self):
        # CodeRabbit on 29b4be0: the driver reports -1 for a WITH-prefixed write. DDL after a write keeps -1, not the
        # write's count, which SQLite's changes() would still hold.
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        d.x("INSERT INTO settings(key,value) VALUES('n','0'), ('m','0')")
        counts = d.atomic([
            ("WITH k(key) AS (VALUES ('n')) UPDATE settings SET value='1' WHERE key IN (SELECT key FROM k)", ()),
            ("WITH \"select\"(key) AS (SELECT 'none') UPDATE settings SET value='2' "
             "WHERE key IN (SELECT key FROM \"select\")", ()),
            ("WITH k AS (SELECT 'm' AS key), j AS (SELECT 1) DELETE FROM settings "
             "WHERE key IN (SELECT key FROM k)", ()),
            ("CREATE TABLE after_write(x)", ())])
        self.assertEqual(counts, [1, 0, 1, -1])
        self.assertEqual((d.get("n"), d.get("m")), ("1", None))

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35, 0), "AS MATERIALIZED needs SQLite 3.35 or newer")
    def test_with_materialization_hint_still_reports_the_rows_it_changed(self):
        # Fluffle review of 834e3d3: the materialization hint is a 3.35 feature, so it stays out of the portable test.
        d = DB(":memory:")
        self.addCleanup(d._mem.close)
        d.x("INSERT INTO settings(key,value) VALUES('m','0'), ('n','0')")
        counts = d.atomic([("WITH k AS MATERIALIZED (SELECT 'm' AS key) DELETE FROM settings "
                            "WHERE key IN (SELECT key FROM k)", ())])
        self.assertEqual(counts, [1])
        self.assertIsNone(d.get("m"))


if __name__ == "__main__":
    unittest.main()
