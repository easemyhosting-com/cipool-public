"""SQLite store. One short-lived connection per call keeps threads safe (WAL mode)."""
import fcntl, os, re, sqlite3, time, threading, weakref
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS owners(
  login TEXT PRIMARY KEY, enabled INTEGER DEFAULT 1, allowance_minutes INTEGER DEFAULT 2000,
  reserve_minutes INTEGER DEFAULT 200, hysteresis_minutes INTEGER DEFAULT 100,
  token_ok INTEGER DEFAULT 0, token_note TEXT DEFAULT '', last_target TEXT DEFAULT '',
  fail_count INTEGER DEFAULT 0, used REAL, remaining REAL, reserve REAL, checked_at REAL,
  usage_mode TEXT DEFAULT 'auto', usage_source TEXT DEFAULT '', estimate_used REAL, coverage REAL,
  hosted_usd REAL, pool_minutes REAL, pool_saved_usd REAL, ledger_synced_at REAL,
  token_kind TEXT DEFAULT '', account_type TEXT NOT NULL DEFAULT 'user', billing_note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS repos(
  full_name TEXT PRIMARY KEY, owner TEXT, name TEXT, private INTEGER, archived INTEGER DEFAULT 0,
  enabled INTEGER DEFAULT 0, priority INTEGER DEFAULT 5, max_slots INTEGER DEFAULT 0,
  expected_job_minutes INTEGER DEFAULT 6, concurrent_jobs INTEGER DEFAULT 1,
  workflow_verified INTEGER NOT NULL DEFAULT 0,
  jobs_checked_at REAL, jobs_poll_started_at REAL,
  ci_runner TEXT DEFAULT '', last_seen REAL, accessible INTEGER NOT NULL DEFAULT 1, github_id INTEGER);
CREATE TABLE IF NOT EXISTS managed_variables(
  repo TEXT PRIMARY KEY, owner TEXT NOT NULL, github_id INTEGER, value TEXT NOT NULL,
  updated_at REAL NOT NULL, recovery_pending INTEGER NOT NULL DEFAULT 0, recovery_status TEXT NOT NULL DEFAULT '',
  baseline_updated_at TEXT);
CREATE TABLE IF NOT EXISTS routing_write_intents(
  repo TEXT PRIMARY KEY, owner TEXT NOT NULL, github_id INTEGER, value TEXT NOT NULL, started_at REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'sending', restore_requested INTEGER NOT NULL DEFAULT 0, prior TEXT);
CREATE TABLE IF NOT EXISTS manual_recoveries(
  repo TEXT PRIMARY KEY, owner TEXT NOT NULL, github_id INTEGER, requested_at REAL NOT NULL,
  reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS recovery_write_fences(
  repo TEXT PRIMARY KEY, process TEXT NOT NULL, attempt TEXT NOT NULL, opened_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS machines(
  name TEXT PRIMARY KEY, kind TEXT DEFAULT 'ssh', host TEXT, ssh_user TEXT DEFAULT '', node_id TEXT,
  os TEXT DEFAULT '', arch TEXT DEFAULT '', enabled INTEGER DEFAULT 0, slots INTEGER DEFAULT 0,
  class TEXT DEFAULT 'always_on', extra_labels TEXT DEFAULT '', online INTEGER DEFAULT 0,
  detail TEXT DEFAULT '', last_seen REAL, fail_count INTEGER DEFAULT 0, backoff_until REAL DEFAULT 0,
  probe_checked_at REAL, capacity_checked_at REAL, cpu_cores INTEGER, cpu_load REAL,
  ram_total_mib INTEGER, ram_available_mib INTEGER, allowed TEXT NOT NULL DEFAULT '',
  health_override TEXT NOT NULL DEFAULT '', ever_enabled INTEGER NOT NULL DEFAULT 0,
  docker_mode TEXT NOT NULL DEFAULT '', container_runtime TEXT NOT NULL DEFAULT '', backend TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS machine_heartbeats(
  machine TEXT, ts REAL, ok INTEGER, load1 REAL, ram_available_mib INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS machine_heartbeats_machine ON machine_heartbeats(machine, ts);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, run_id INTEGER, repo TEXT, workflow TEXT, job_name TEXT, labels TEXT,
  status TEXT, conclusion TEXT, runner_name TEXT, is_fork INTEGER DEFAULT 0,
  created_at REAL, started_at REAL, completed_at REAL, html_url TEXT, seen_at REAL, priority_until REAL);
CREATE TABLE IF NOT EXISTS runners(
  name TEXT PRIMARY KEY, machine TEXT, repo TEXT, runner_id INTEGER, state TEXT,
  spawned_at REAL, seen_at REAL, ended_at REAL, labels TEXT, job_started_at REAL, deadline_at REAL);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, owner TEXT, repo TEXT, target TEXT, reason TEXT,
  allowance REAL, used REAL, reserve REAL, remaining REAL, applied INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, key TEXT, detail TEXT, resolved_at REAL,
  notification_pending INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS usage_jobs(
  job_id INTEGER PRIMARY KEY, run_id INTEGER, run_attempt INTEGER, owner TEXT, repo TEXT,
  kind TEXT, minutes INTEGER, completed_at REAL, workflow TEXT, job_name TEXT, labels TEXT,
  timing_runner TEXT, run_seconds REAL, queue_seconds REAL);
CREATE INDEX IF NOT EXISTS usage_jobs_owner ON usage_jobs(owner, completed_at);
CREATE TABLE IF NOT EXISTS usage_runs(
  run_id INTEGER, run_attempt INTEGER, repo TEXT, PRIMARY KEY(run_id, run_attempt));
CREATE TABLE IF NOT EXISTS usage_frozen_history(
  owner TEXT PRIMARY KEY, month INTEGER NOT NULL, version TEXT NOT NULL DEFAULT (hex(randomblob(16))),
  scan_cutoff INTEGER NOT NULL DEFAULT 0, windows TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS usage_calibration(
  owner TEXT, month TEXT, exact REAL, estimate REAL, checked_at REAL, repositories TEXT,
  count_self_hosted INTEGER, billing_preweighted INTEGER, PRIMARY KEY(owner, month));
"""


def default_home():
    return os.environ.get("CIPOOL_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share", "cipool")


def _ensure_private_file(path):
    """Create a new app-owned file with owner-only permissions; leave existing files alone."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    else:
        os.close(fd)


def _ensure_default_home(path):
    """Create the app's state directory privately without changing an existing directory or mount."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass


class DB:
    def __init__(self, path=None):
        default_path = not path
        home = default_home() if default_path else None
        self.path = path or os.path.join(home, "cipool.db")
        self._lock = threading.RLock()
        self._operations = {name: threading.Lock() for name in ("dispatch", "router", "discovery", "mode")}
        self.live_guard = None
        self._mem = None
        if self.path == ":memory:":
            self._mem = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem.row_factory = sqlite3.Row
            # The store owns this one long-lived connection: close it with the store (close(), or when the store is
            # discarded) instead of leaving it to garbage collection, which warns about an unclosed database.
            self._closer = weakref.finalize(self, self._mem.close)
        else:
            self.path = os.path.realpath(self.path)
            if default_path:
                _ensure_default_home(os.path.dirname(self.path))
            else:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
            _ensure_private_file(self.path)
        self.script(SCHEMA)
        self._migrate()

    def _migrate(self):
        with self._lock:
            c = self._conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                additions = {
                    "repos": {"workflow_verified": "INTEGER NOT NULL DEFAULT 0", "jobs_checked_at": "REAL",
                              "jobs_poll_started_at": "REAL", "accessible": "INTEGER NOT NULL DEFAULT 1",
                              "github_id": "INTEGER"},
                    # GitHub's updated_at read right after CIPool's confirmed write. NULL (including every write
                    # recorded before this column existed) means no baseline, so recovery stays manual.
                    "managed_variables": {"baseline_updated_at": "TEXT"},
                    "routing_write_intents": {"prior": "TEXT"},
                    "runners": {"labels": "TEXT", "job_started_at": "REAL", "deadline_at": "REAL"},
                    # NULL marks a job recorded before these were collected; a later scan fills them in.
                    "usage_jobs": {"workflow": "TEXT", "job_name": "TEXT", "labels": "TEXT",
                                   "timing_runner": "TEXT", "run_seconds": "REAL", "queue_seconds": "REAL"},
                    "machines": {"node_id": "TEXT", "probe_checked_at": "REAL", "capacity_checked_at": "REAL",
                                 "cpu_cores": "INTEGER", "cpu_load": "REAL",
                                 "ram_total_mib": "INTEGER", "ram_available_mib": "INTEGER",
                                 "allowed": "TEXT NOT NULL DEFAULT ''",
                                 "health_override": "TEXT NOT NULL DEFAULT ''",
                                 "ever_enabled": "INTEGER NOT NULL DEFAULT 0",
                                 "docker_mode": "TEXT NOT NULL DEFAULT ''",
                                 "container_runtime": "TEXT NOT NULL DEFAULT ''",
                                 "backend": "TEXT NOT NULL DEFAULT ''"},
                    "jobs": {"priority_until": "REAL"},
                    "alerts": {"notification_pending": "INTEGER NOT NULL DEFAULT 0"},
                    "usage_calibration": {"repositories": "TEXT", "count_self_hosted": "INTEGER",
                                          "billing_preweighted": "INTEGER"},
                    "owners": {"usage_mode": "TEXT DEFAULT 'auto'", "usage_source": "TEXT DEFAULT ''",
                               "estimate_used": "REAL", "coverage": "REAL", "hosted_usd": "REAL",
                               "pool_minutes": "REAL", "pool_saved_usd": "REAL", "ledger_synced_at": "REAL",
                               "token_kind": "TEXT DEFAULT ''",
                               # 'user' or 'organization'; rows stored before organizations were supported are
                               # users until discovery reads the App installation's account type.
                               "account_type": "TEXT NOT NULL DEFAULT 'user'",
                               "billing_note": "TEXT NOT NULL DEFAULT ''"},
                }
                for table, columns in additions.items():
                    fields = {row["name"] for row in c.execute(f"PRAGMA table_info({table})")}
                    for name, definition in columns.items():
                        if name not in fields:
                            c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                            if (table, name) == ("usage_jobs", "timing_runner"):
                                # Revisit closed windows once for this month's timing backfill.
                                c.execute("DELETE FROM usage_frozen_history")
                            if (table, name) == ("repos", "accessible"):
                                # Older versions kept repositories that left the account's visible set. Treat
                                # every stored row as unconfirmed until discovery lists it again, so neither the
                                # ledger nor routing reads a repository that no longer exists.
                                c.execute("UPDATE repos SET accessible=0")
                            if (table, name) == ("machines", "ever_enabled"):
                                # History is unknown for older rows: keep anything that looks configured.
                                present = {row["name"] for row in c.execute("PRAGMA table_info(machines)")}
                                configured = [f"COALESCE({col},{empty})<>{empty}" for col, empty in
                                              (("enabled", "0"), ("slots", "0"), ("ssh_user", "''"), ("allowed", "''"))
                                              if col in present]
                                if configured:
                                    c.execute(f"UPDATE machines SET ever_enabled=1 WHERE {' OR '.join(configured)}")
                self._install_ledger_scope_triggers(c)
                c.commit()
            except BaseException:
                c.rollback()
                raise
            finally:
                if self._mem is None:
                    c.close()

    @staticmethod
    def _install_ledger_scope_triggers(c):
        """Drop frozen windows when the owner's accessible private repository scope changes."""
        columns = {row["name"] for row in c.execute("PRAGMA table_info(repos)")}
        if not {"owner", "full_name", "private", "accessible", "github_id"} <= columns:
            return
        c.execute("""CREATE TRIGGER IF NOT EXISTS usage_scope_insert AFTER INSERT ON repos
                     WHEN NEW.private=1 AND NEW.accessible=1
                     BEGIN DELETE FROM usage_frozen_history WHERE owner=NEW.owner; END""")
        c.execute("""CREATE TRIGGER IF NOT EXISTS usage_scope_delete AFTER DELETE ON repos
                     WHEN OLD.private=1 AND OLD.accessible=1
                     BEGIN DELETE FROM usage_frozen_history WHERE owner=OLD.owner; END""")
        c.execute("""CREATE TRIGGER IF NOT EXISTS usage_scope_update
                     AFTER UPDATE OF private, accessible, github_id, owner, full_name ON repos
                     WHEN (OLD.private=1 AND OLD.accessible=1 OR NEW.private=1 AND NEW.accessible=1)
                       AND (OLD.private IS NOT NEW.private OR OLD.accessible IS NOT NEW.accessible
                            OR OLD.github_id IS NOT NEW.github_id OR OLD.owner IS NOT NEW.owner
                            OR OLD.full_name IS NOT NEW.full_name)
                     BEGIN DELETE FROM usage_frozen_history WHERE owner IN (OLD.owner, NEW.owner); END""")

    @contextmanager
    def operation(self, name, blocking=True):
        """Serialize work that spans SQL calls and external operations."""
        if self._mem is not None:
            lock = self._operations[name]
            acquired = lock.acquire(blocking)
            try:
                yield acquired
            finally:
                if acquired:
                    lock.release()
            return
        path = f"{self.path}.{name}.lock"
        _ensure_private_file(path)
        with open(path, "a", encoding="utf-8") as handle:
            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(handle, flags)
            except BlockingIOError:
                yield False
            else:
                yield True

    def close(self):
        """Close the in-memory connection. A file-backed store holds no connection between calls."""
        if self._mem is not None:
            self._closer()

    def _conn(self):
        if self._mem is not None:
            return self._mem
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def script(self, sql):
        with self._lock:
            c = self._conn()
            try:
                c.executescript(sql)
                c.commit()
            finally:
                if self._mem is None:
                    c.close()

    def x(self, sql, args=()):
        with self._lock:
            c = self._conn()
            try:
                cur = c.execute(sql, args)
                c.commit()
                return (cur.lastrowid or cur.rowcount) if cur.rowcount else 0
            except BaseException:
                c.rollback()
                raise
            finally:
                if self._mem is None:
                    c.close()

    # Statements that end or nest a transaction. One inside atomic() would commit part of the batch before a later failure.
    _TRANSACTION_KEYWORD = re.compile(r"(BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.IGNORECASE)
    # The only statements atomic() runs: DML (including RETURNING and a leading WITH) and DDL, which SQLite rolls back
    # with the rest of the batch. PRAGMA, ATTACH, DETACH, VACUUM and the like change connection state or cannot run in a
    # transaction, so a failed batch could not undo them.
    _ROLLBACK_SAFE_KEYWORD = re.compile(r"(INSERT|UPDATE|DELETE|REPLACE|WITH|CREATE|DROP|ALTER)\b", re.IGNORECASE)

    @staticmethod
    def _statement_start(sql):
        """Index of the first keyword of `sql`, after the leading trivia SQLite skips, or None if there is none.

        Skipped: whitespace, a UTF-8 byte order mark (U+FEFF, which SQLite treats as whitespace), empty statements (";":
        SQLite runs "; COMMIT" as a COMMIT), "--" line comments and "/* */" block comments. An unterminated comment runs
        to the end of the text, so nothing follows it. A linear scan, not a regex repetition:
        overlapping alternatives there backtrack exponentially on input such as "/*" + "*//*" * n."""
        i, n = 0, len(sql)
        while i < n:
            if sql[i].isspace() or sql[i] in ";\ufeff":
                i += 1
            elif sql.startswith("--", i):
                i = sql.find("\n", i)
                if i < 0:
                    return None
            elif sql.startswith("/*", i):
                i = sql.find("*/", i + 2)
                if i < 0:
                    return None
                i += 2
            else:
                break
        return i

    @classmethod
    def _starts_with_transaction_control(cls, sql):
        """True when `sql`, after the leading trivia SQLite skips, starts with a transaction-control keyword."""
        i = cls._statement_start(sql)
        return i is not None and cls._TRANSACTION_KEYWORD.match(sql, i) is not None

    @classmethod
    def _rolls_back(cls, sql):
        """True when `sql` is a statement a failed atomic() batch rolls back: DML or DDL."""
        i = cls._statement_start(sql)
        return i is not None and cls._ROLLBACK_SAFE_KEYWORD.match(sql, i) is not None

    def atomic(self, statements):
        """Run (sql, args) statements in one transaction: all commit or none do. Returns each one's row count.

        Only DML (INSERT, UPDATE, DELETE, REPLACE, with RETURNING or a leading WITH) and DDL (CREATE, DROP, ALTER) are
        accepted, and anything else is refused before anything runs. Transaction control (BEGIN, COMMIT, END, ROLLBACK,
        SAVEPOINT, RELEASE) would end atomic()'s own transaction, and PRAGMA or ATTACH changes are not undone by its
        rollback."""
        statements = list(statements)
        for sql, _args in statements:
            if self._starts_with_transaction_control(sql):
                raise ValueError("DB.atomic does not accept transaction-control statements")
            if not self._rolls_back(sql):
                raise ValueError("DB.atomic accepts only DML and DDL statements, which roll back together")
        with self._lock:
            c = self._conn()
            try:
                # Opened explicitly: the driver begins a transaction implicitly only before DML, so DDL run first (and
                # any statement before the first DML) would otherwise commit on its own and survive the rollback.
                if not c.in_transaction:
                    c.execute("BEGIN")
                counts = []
                for sql, args in statements:
                    cur = c.execute(sql, args)
                    cur.fetchall()  # the driver updates rowcount of row-producing DML (RETURNING) only once drained
                    counts.append(cur.rowcount)
                c.commit()
                return counts
            except BaseException:
                c.rollback()
                raise
            finally:
                if self._mem is None:
                    c.close()

    def q(self, sql, args=()):
        with self._lock:
            c = self._conn()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                if self._mem is None:
                    c.close()

    def one(self, sql, args=()):
        r = self.q(sql, args)
        return r[0] if r else None

    # settings -------------------------------------------------------------
    def get(self, key, default=None):
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def put(self, key, value):
        self.x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))

    def is_live(self):
        return self.get("apply", "0") == "1" and (self.live_guard is None or self.live_guard())

    # alerts ---------------------------------------------------------------
    def raise_alert(self, kind, key, detail, notifier=None, *, defer_notification=False, writes=()):
        """Open an alert once per key and optionally notify later. Return True for a new alert.

        writes: (sql, args) statements that commit in the same transaction as the alert row. A deferred notification
        is claimed in that transaction too, so a failed claim also undoes the writes and a retry never repeats them."""
        writes = list(writes)  # read once: a generator would have no length below
        statements = [*writes, ("""INSERT INTO alerts(ts,kind,key,detail,notification_pending)
            SELECT ?,?,?,?,? WHERE NOT EXISTS (
                SELECT 1 FROM alerts WHERE kind=? AND key=? AND resolved_at IS NULL)""",
                          (time.time(), kind, key, detail, int(defer_notification and notifier is None), kind, key))]
        if notifier:
            statements.append(("""UPDATE alerts SET notification_pending=0
                WHERE kind=? AND key=? AND resolved_at IS NULL AND notification_pending=1""", (kind, key)))
        counts = self.atomic(statements)
        inserted = counts[len(writes)]
        if notifier:
            should_notify = inserted or counts[-1]
            if should_notify:
                try:
                    notifier(kind, key, detail)
                except Exception:
                    pass
        return bool(inserted)

    def resolve_alert(self, kind, key):
        self.x("UPDATE alerts SET resolved_at=? WHERE kind=? AND key=? AND resolved_at IS NULL",
               (time.time(), kind, key))
