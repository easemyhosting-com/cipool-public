"""Outbound workers: machines the controller cannot reach, which connect to it over HTTPS (docs/OUTBOUND_WORKERS.md).

Link owns the controller's side: invitations, approvals with one-time codes, sessions and leases. OutboundBackend fits
a connected worker into the dispatcher like any other backend. make_handler serves the worker API on its own listener,
which has no dashboard route; the dashboard accepts nothing signed by a worker.
"""
import fcntl, hashlib, hmac, json, os, re, secrets, socket, sqlite3, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import machine_history, workerlink as wire
from .machines import BACKENDS, StopUnconfirmed, WorkerBackend, parse_allow_list, validate_runner_config

KIND = "outbound"
DEFAULTS = {"url": "", "port": 8789, "session_hours": 8}
INVITE_S = 600
CODE_S = 300
CODE_TRIES = 5
OFFER_S = 60  # a job no worker collects in this time is withdrawn
RECEIPT_S = 30  # a job collected but never confirmed is withdrawn; it is not sent a second time
SILENT_S = 90  # no message for this long: offline, no new job
STOP_WAIT_S = 3  # an idle runner ends within this; a longer stop is confirmed by a later pass
REQUEST_S = 15  # to send a whole request
MAX_CONNECTIONS = 32
REREAD_S = 1  # how often a message with an unknown ID may cause one read of the known ones
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,39}")
IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
ACTIVE = "('offered','sent','running','stopping')"

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbound_invites(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, repos TEXT NOT NULL, secret BLOB, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbound_workers(
  name TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbound_requests(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, repos TEXT, key TEXT NOT NULL, session_key TEXT NOT NULL, box_key TEXT NOT NULL,
  arch TEXT NOT NULL, version TEXT NOT NULL, image TEXT NOT NULL, expires REAL NOT NULL,
  salt BLOB, code BLOB, tries INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbound_sessions(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, session_key TEXT NOT NULL, box_key TEXT NOT NULL,
  arch TEXT NOT NULL, version TEXT NOT NULL, image TEXT NOT NULL, started REAL NOT NULL, expires REAL NOT NULL,
  seen REAL NOT NULL, busy INTEGER NOT NULL DEFAULT 1, seq INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbound_leases(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, session TEXT NOT NULL, runner TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
  changed REAL NOT NULL);
"""


def settings(cfg):
    """The checked [outbound_workers] table. An empty url turns the feature off."""
    table = {**DEFAULTS, **cfg.get("outbound_workers", {})}
    if set(table) != set(DEFAULTS):
        raise ValueError(f"[outbound_workers] may set only: {', '.join(DEFAULTS)}")
    if table["url"] != "":
        try:
            wire.controller_url(table["url"])
        except ValueError as error:
            raise ValueError(f"[outbound_workers] url: {error}") from None
    for key, low, high in (("port", 1024, 65535), ("session_hours", 1, 24)):
        if type(table[key]) is not int or not low <= table[key] <= high:
            raise ValueError(f"[outbound_workers] {key} must be a whole number from {low} to {high}")
    return table


def load_key(path):
    """The controller's identity, created once with owner-only access. Replacing it means connecting every worker again."""
    with open(path + ".lock", "a", encoding="utf-8") as lock:
        os.chmod(path + ".lock", 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, "rb") as file:
                if os.fstat(file.fileno()).st_mode & 0o077:
                    raise RuntimeError(f"{path} is readable by other users; set its mode to 600")
                return wire.SigningKey(wire.unb64(file.read().decode("ascii").strip(), 32))
        except FileNotFoundError:
            key = wire.SigningKey()
            temporary = f"{path}.{os.getpid()}"
            with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                file.write(wire.b64(key.seed))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            return key


def _hash(salt, code):
    return hashlib.sha256(salt + code.encode()).digest()


def _text(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise wire.Refused
    return value


class Link:
    def __init__(self, db, cfg, key, now=time.time, notify=None):
        self.db, self.now, self.notify = db, now, notify
        self.cfg = settings(cfg)
        self.key = key
        self.changed = threading.Condition()
        self._lock = threading.Lock()  # one state change at a time; never held while waiting
        self._boxes = {}  # lease -> encrypted runner configuration, in memory only, removed when sent
        self._calls = {}  # lease -> the dispatcher's callbacks
        self._nonces = {}
        self._polls = {}  # session -> its newest poll; an older one, left by a dropped connection, must not act
        self._started = now()
        self._known = frozenset()  # what a sender may name itself by; see _expects
        self._known_lock = threading.Lock()  # taken last; never held while taking another lock of this object
        self._read_at = None
        db.script(SCHEMA)
        with self._known_lock:
            self._read_known()  # so connected workers are known from the first message after a restart

    @property
    def enabled(self):
        return bool(self.cfg["url"])

    # --- known senders ------------------------------------------------------------------------------------------------
    def _expects(self, sender):
        """True when this ID or key may belong to a stored row. Answered from memory, because anyone can send a message.

        Another process, such as the CLI, can add rows, so an unknown sender causes a new read, at most one each REREAD_S.
        A row that is gone may still be named here; the caller reads the row itself."""
        # One caller reads at a time. The others are answered at once, so a slow database cannot hold their connections.
        if sender not in self._known and self._known_lock.acquire(blocking=False):
            try:
                if self._read_at is None or time.monotonic() - self._read_at >= REREAD_S:
                    self._read_known()
            finally:
                self._known_lock.release()
        return sender in self._known

    def _read_known(self):
        """Read the known senders again, which also forgets the deleted ones. Runs under _known_lock."""
        self._read_at = time.monotonic()  # first, so a failing database is not asked more often
        rows = self.db.q("""SELECT 'join' op, id FROM outbound_invites UNION ALL SELECT 'code', id FROM outbound_requests
                            UNION ALL SELECT 'hello', key FROM outbound_workers
                            UNION ALL SELECT 'session', id FROM outbound_sessions""")
        self._known = frozenset((row["op"], row["id"]) for row in rows)

    def _expect(self, *senders):
        """Remember rows this process has just stored, so their first message does not wait for the next read."""
        with self._known_lock:
            self._known |= set(senders)

    # --- the owner's side: called from the signed-in dashboard or the CLI ---------------------------------------------
    def invite(self, name, repos):
        """Create the one-time link for a new worker that may run `repos` (OWNER/REPO names)."""
        if not self.enabled:
            raise ValueError("Set url in [outbound_workers] first.")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("Use 1-40 letters, digits or hyphens for the worker name.")
        if not isinstance(repos, list) or not repos or not all(isinstance(r, str) and r.count("/") == 1 for r in repos):
            raise ValueError("Choose at least one repository.")
        allowed = parse_allow_list(",".join(repos))
        known = {row["full_name"].lower() for row in self.db.q("SELECT full_name FROM repos WHERE enabled=1 AND private=1")}
        if set(allowed) - known:
            raise ValueError("Choose repositories that are enabled for the pool.")
        invite, secret = secrets.token_urlsafe(18), secrets.token_bytes(32)
        with self._lock:
            self._forget_expired()
            if self.db.one("SELECT 1 FROM machines WHERE lower(name)=lower(?)", (name,)):
                raise ValueError("A worker with this name already exists.")
            self.db.atomic([
                ("DELETE FROM outbound_invites WHERE lower(name)=lower(?)", (name,)),
                ("INSERT INTO outbound_invites VALUES(?,?,?,?,?)",
                 (invite, name, ",".join(allowed), secret, self.now() + INVITE_S))])
            self._expect(("join", invite))
        return {"link": wire.invitation(self.cfg["url"], invite, secret, self.key.public), "expires_in": INVITE_S}

    def pending(self):
        """Connection requests waiting for the owner, without anything secret."""
        rows = self.db.q("SELECT * FROM outbound_requests WHERE expires>? AND code IS NULL ORDER BY expires", (self.now(),))
        return [{"id": r["id"], "name": r["name"], "first": r["repos"] is not None, "arch": r["arch"],
                 "repos": self._repos(r), "words": self._words(r), "expires_in": int(r["expires"] - self.now())}
                for r in rows]

    def _repos(self, request):
        if request["repos"] is not None:
            return request["repos"].split(",")
        machine = self.db.one("SELECT allowed FROM machines WHERE name=?", (request["name"],))
        return machine["allowed"].split(",") if machine and machine["allowed"] else []

    def _words(self, r):
        return wire.check_words(self.key.public, r["key"], r["session_key"], r["id"])

    def approve(self, request):
        """Approve one waiting request and return its code. The code is shown once and only its hash is kept."""
        code, salt = wire.new_code(), secrets.token_bytes(16)
        with self._lock:
            done = self.db.atomic([("""UPDATE outbound_requests SET salt=?, code=?, tries=0, expires=?
                                       WHERE id=? AND code IS NULL AND expires>?""",
                                    (salt, _hash(salt, code), self.now() + CODE_S, request, self.now()))])[0]
        if not done:
            raise ValueError("This request has expired or was already handled. Start the worker again.")
        return {"code": wire.show_code(code), "expires_in": CODE_S}

    def decline(self, request):
        with self._lock:
            self.db.x("DELETE FROM outbound_requests WHERE id=?", (request,))

    def revoke(self, name, *, actor="controller", source="controller"):
        """Cut a worker off: its key stops working at once, and a job it runs ends when it next hears from here."""
        # "mode" also keeps out other processes: a session cannot open while its worker is revoked with the CLI. It is
        # always taken before the lock of this object.
        now = self.now()
        with self.db.operation("mode"), self._lock:
            with self.db.transaction() as c:
                if not c.execute("SELECT 1 FROM outbound_workers WHERE name=?", (name,)).fetchone():
                    raise ValueError("unknown outbound worker")
                before = machine_history.read(c, name)
                for sql, args in (
                        ("DELETE FROM outbound_workers WHERE name=?", (name,)),
                        ("DELETE FROM outbound_requests WHERE name=?", (name,)),
                        ("UPDATE outbound_sessions SET expires=0 WHERE name=?", (name,)),
                        ("UPDATE machines SET enabled=0, online=0 WHERE name=? AND kind=?", (name, KIND)),
                        (f"""UPDATE outbound_leases SET state='stopping', changed=?
                             WHERE name=? AND state IN {ACTIVE} AND state!='stopping'""", (now, name))):
                    c.execute(sql, args)
                machine_history.record(c, name, "outbound-revoke", before, machine_history.read(c, name),
                                       actor=actor, source=source, ts=now)
        self._wake()

    def workers(self):
        """{name: seconds left in its session, or 0} for every connected or known outbound worker."""
        return {r["name"]: max(0, int((r["expires"] or 0) - self.now())) for r in self.db.q(
            """SELECT w.name, MAX(s.expires) expires FROM outbound_workers w
               LEFT JOIN outbound_sessions s ON s.name=w.name GROUP BY w.name""")}

    # --- the dispatcher's side ----------------------------------------------------------------------------------------
    def session(self, name):
        """The worker's open session if it was heard from recently, else None."""
        return self.db.one("SELECT * FROM outbound_sessions WHERE name=? AND expires>? AND seen>?",
                           (name, self.now(), self.now() - SILENT_S))

    def ready(self, name):
        """True when the worker is connected and last said it was free. Its runner needs a moment between jobs."""
        session = self.session(name)
        return session is not None and not session["busy"]

    def refresh(self):
        """Mark workers online or offline and settle leases that ran out. Called once per tick."""
        with self._lock:
            self._forget_expired()
            with self._known_lock:
                self._read_known()
            for m in self.db.q("SELECT name, online FROM machines WHERE kind=?", (KIND,)):
                online = int(self.session(m["name"]) is not None)
                if online != m["online"]:
                    self.db.x("UPDATE machines SET online=? WHERE name=?", (online, m["name"]))
            self._settle()
            # A lease ended by another process, such as a cleanup from the CLI, leaves its configuration here otherwise.
            active = {r["id"] for r in self.db.q(f"SELECT id FROM outbound_leases WHERE state IN {ACTIVE}")}
            for lease in set(self._boxes) - active:
                self._boxes.pop(lease)
                self._calls.pop(lease, None)

    def _forget_expired(self):
        now = self.now()
        self.db.atomic([("DELETE FROM outbound_invites WHERE expires<=?", (now,)),
                        ("DELETE FROM outbound_requests WHERE expires<=?", (now,)),
                        # An ended lease shows that its runner is over (over): keep it until the runner is cleaned up.
                        ("""DELETE FROM outbound_leases WHERE state='ended' AND changed<?
                            AND runner NOT IN (SELECT name FROM runners WHERE state!='gone')""", (now - 86400,)),
                        ("DELETE FROM outbound_sessions WHERE expires<? AND seen<?", (now - 86400, now - 86400))])

    def _settle(self):
        """End leases that were not collected or confirmed in time, or whose worker has been silent for too long.

        Runs under the lock that every message takes, so a message cannot change a lease between the read and the end."""
        now = self.now()
        for lease in self.db.q(f"""SELECT l.id, l.state, l.changed, COALESCE(s.seen, 0) seen,
                                          COALESCE(s.expires, 0) expires FROM outbound_leases l
                                   LEFT JOIN outbound_sessions s ON s.id=l.session WHERE l.state IN {ACTIVE}"""):
            limit = {"offered": OFFER_S, "sent": RECEIPT_S}.get(lease["state"])
            if limit is not None and now - lease["changed"] > limit:
                # 'sent' may have arrived without its receipt: the worker is told to stop it before it counts as over.
                if lease["state"] == "offered":
                    self._end(lease["id"], failed=True)
                else:
                    self._move(lease["id"], "sent", "stopping")
            elif lease["state"] == "stopping" and now - lease["changed"] > wire.CONTROLLER_GIVE_UP_S:
                # Told to stop, or silent for so long that it stopped itself. A worker that only claims to be busy
                # does not keep the slot.
                self._end(lease["id"], failed=True)
            elif lease["state"] == "running" and now - max(lease["seen"], lease["changed"]) > wire.CONTROLLER_GIVE_UP_S:
                self._end(lease["id"], failed=True)
            elif lease["state"] == "running" and now > lease["expires"] + wire.FINISH_S:
                self._move(lease["id"], "running", "stopping")
                self._wake()

    def _move(self, lease, old, new):
        return self.db.atomic([("UPDATE outbound_leases SET state=?, changed=? WHERE id=? AND state=?",
                                (new, self.now(), lease, old))])[0] == 1

    def _end(self, lease, failed=False, usage=""):
        """End a lease once and report it to the dispatcher."""
        ended = self.db.atomic([(f"UPDATE outbound_leases SET state='ended', changed=? WHERE id=? AND state IN {ACTIVE}",
                                 (self.now(), lease))])[0]
        if ended:  # only one caller ends it, and only that one reports it
            self._boxes.pop(lease, None)
            on_failure, on_exit, on_output = self._calls.pop(lease, (None, None, None))
            if usage and on_output:
                on_output(usage.encode())
            if failed and on_failure:
                on_failure(1)
            elif not failed and on_exit:
                on_exit()
            self._wake()

    def offer(self, name, expected, runner, jit, calls):
        """Hold one job for the worker's session `expected` to collect. Raises RuntimeError when it cannot take one, or when
        the worker has started again since the caller checked that session."""
        with self._lock:
            session = self.session(name)
            if not session or session["id"] != expected:
                raise RuntimeError("the worker is not connected")
            if self.db.one(f"SELECT 1 FROM outbound_leases WHERE name=? AND state IN {ACTIVE}", (name,)):
                raise RuntimeError("the worker already has a job")
            lease = secrets.token_urlsafe(18)
            self._boxes[lease] = wire.seal(session["box_key"], jit.encode(), session["id"], lease)
            self._calls[lease] = calls
            try:
                self.db.x("INSERT INTO outbound_leases VALUES(?,?,?,?,'offered',?)",
                          (lease, name, session["id"], runner, self.now()))
            except BaseException:
                self._boxes.pop(lease), self._calls.pop(lease)
                raise
        self._wake()

    def ended(self):
        """Runners the dispatcher still tracks on a disconnected worker although their lease is over."""
        return [r["name"] for r in self.db.q(f"""SELECT r.name FROM runners r JOIN machines m ON m.name=r.machine
            WHERE m.kind=? AND m.online=0 AND r.state IN ('starting','idle','busy') AND NOT EXISTS (
                SELECT 1 FROM outbound_leases l WHERE l.runner=r.name AND l.state IN {ACTIVE})""", (KIND,))]

    def over(self, runner):
        """True when the worker itself confirmed that this runner's job ended, or the lease was given up."""
        return self.db.one("SELECT 1 FROM outbound_leases WHERE runner=? AND state='ended'", (runner,)) is not None

    def runners(self, name):
        return {r["runner"] for r in
                self.db.q(f"SELECT runner FROM outbound_leases WHERE name=? AND state IN {ACTIVE}", (name,))}

    def stop(self, runner, wait_s=STOP_WAIT_S):
        """End a runner's lease. A job already collected ends only when the worker says so."""
        lease = self.db.one(f"SELECT id FROM outbound_leases WHERE runner=? AND state IN {ACTIVE}", (runner,))
        if not lease:
            return
        if self._move(lease["id"], "offered", "stopping"):
            return self._end(lease["id"])
        asked = self._move(lease["id"], "sent", "stopping") or self._move(lease["id"], "running", "stopping")
        self._wake()
        # Only the first request waits, so a worker that does not stop cannot slow every later pass.
        deadline = time.monotonic() + (wait_s if asked else 0)
        while self.db.one(f"SELECT 1 FROM outbound_leases WHERE id=? AND state IN {ACTIVE}", (lease["id"],)):
            left = deadline - time.monotonic()
            if left <= 0:
                raise StopUnconfirmed("the worker has not confirmed that the job ended")
            with self.changed:
                self.changed.wait(min(left, 0.5))

    def _wake(self):
        with self.changed:
            self.changed.notify_all()

    # --- the worker's side --------------------------------------------------------------------------------------------
    FIELDS = {
        "join": {"invite", "proof", "key", "start"},
        "hello": {"key", "start"},
        "code": {"request", "code"},
        "poll": {"session", "busy", "seq"},
        "got": {"session", "lease"},
        "done": {"session", "lease", "usage"},
    }
    START = {"session_key", "box_key", "arch", "version", "image"}

    def handle(self, op, headers, body):
        """Answer one worker message, or raise Refused. Returns (reply bytes, signature)."""
        fields = self.FIELDS.get(op)
        if not self.enabled or fields is None:
            raise wire.Refused
        try:
            message = json.loads(body)
        except ValueError:
            raise wire.Refused from None
        # Exactly the expected fields: a worker cannot send more than the documentation lists.
        if not isinstance(message, dict) or set(message) != fields:
            raise wire.Refused
        key, row = self._sender(op, message)
        wire.check_request(key, op, headers, body)
        nonce = headers.get("Cipool-Nonce")
        self._fresh(headers.get("Cipool-Time"), nonce)
        reply = json.dumps(getattr(self, "_" + op)(message, row)).encode()
        return reply, wire.sign_reply(self.key, op, nonce, reply)

    def _sender(self, op, message):
        """The key that must have signed this message, and the stored row it belongs to."""
        now = self.now()
        key = _text(message["key"], r"[A-Za-z0-9_-]{43}") if op in ("join", "hello") else None
        kind, sender = {"join": ("join", "invite"), "code": ("code", "request")}.get(op, ("session", "session"))
        kind, sender = ("hello", key) if op == "hello" else (kind, _text(message[sender], wire.ID))
        if not self._expects((kind, sender)):
            raise wire.Refused
        if kind == "join":
            row = self.db.one("SELECT * FROM outbound_invites WHERE id=? AND expires>?", (sender, now))
        elif kind == "hello":
            row = self.db.one("SELECT * FROM outbound_workers WHERE key=?", (sender,))
        elif kind == "code":
            row = self.db.one("SELECT * FROM outbound_requests WHERE id=? AND expires>?", (sender, now))
            key = row and row["key"]
        else:
            row = self.db.one("SELECT * FROM outbound_sessions WHERE id=?", (sender,))
            key = row and row["session_key"]
        if not row:
            raise wire.Refused
        return key, row

    def _fresh(self, stamp, nonce):
        """Accept each signed message once. Messages from before this process started may have been seen by the last one."""
        now = self.now()
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{1,12}", stamp) or abs(int(stamp) - now) > wire.CLOCK_SKEW_S:
            raise wire.Refused
        if int(stamp) <= int(self._started):
            raise wire.Refused
        with self._lock:
            for old in [n for n, until in self._nonces.items() if until < now]:
                del self._nonces[old]
            if nonce in self._nonces:
                raise wire.Refused
            self._nonces[nonce] = now + 2 * wire.CLOCK_SKEW_S + 1

    def _check_start(self, start):
        if not isinstance(start, dict) or set(start) != self.START:
            raise wire.Refused
        wire.unb64(start["session_key"], 32)
        wire.seal(start["box_key"], b"")  # refuses a key that cannot keep a secret
        _text(start["arch"], "x64|arm64")
        _text(start["version"], r"[0-9A-Za-z.+-]{1,32}")
        _text(start["image"], IMAGE)

    def _open_request(self, name, repos, key, start):
        self._check_start(start)
        request = secrets.token_urlsafe(18)
        values = (request, name, repos, key, *(start[f] for f in ("session_key", "box_key", "arch", "version", "image")),
                  self.now() + INVITE_S)
        self.db.atomic([("DELETE FROM outbound_requests WHERE name=?", (name,)),
                        ("""INSERT INTO outbound_requests(id,name,repos,key,session_key,box_key,arch,version,image,expires)
                            VALUES(?,?,?,?,?,?,?,?,?,?)""", values)])
        self._expect(("code", request))
        return {"request": request, "expires_in": INVITE_S,
                "approve": f"{self.cfg['url']}/workers/?connect={request}"}

    def _join(self, message, row):
        start = message["start"] if isinstance(message["start"], dict) else {}
        proof = wire.join_proof(row["secret"], message["key"], start.get("session_key"), start.get("box_key"))
        if not hmac.compare_digest(proof, _text(message["proof"], r"[A-Za-z0-9_-]{43}")):
            raise wire.Refused
        self._check_start(start)  # before the link is used up
        with self._lock:
            # One use: whoever deletes the invitation is the only one to get past it.
            if not self.db.atomic([("DELETE FROM outbound_invites WHERE id=?", (row["id"],))])[0]:
                raise wire.Refused
            return self._open_request(row["name"], row["repos"], message["key"], start)

    def _hello(self, message, row):
        if self.session(row["name"]):
            self.db.raise_alert("outbound-second-start", row["name"],
                                f"{row['name']}: a second copy asked to connect while one is connected. If you did not "
                                "restart it, decline the request and revoke the worker.", self.notify)
        with self._lock:
            return self._open_request(row["name"], None, row["key"], message["start"])

    def _code(self, message, row):
        try:
            code = wire.read_code(message["code"])
        except wire.Refused:
            return {"error": "format"}
        if row["code"] is None:
            return {"error": "waiting"}
        answer = self._try_code(row, code)
        if answer.get("left") == 0:  # outside the locks: a slow notifier must not hold up a change of mode
            self.db.raise_alert("outbound-code", row["name"], f"{row['name']}: too many wrong codes; the "
                                "connection request was cancelled", self.notify)
        return answer

    def _try_code(self, row, code):
        with self.db.operation("mode"), self._lock:
            # Count the try before comparing, so parallel guesses cannot share one.
            if not self.db.atomic([("UPDATE outbound_requests SET tries=tries+1 WHERE id=? AND tries<?",
                                    (row["id"], CODE_TRIES))])[0]:
                raise wire.Refused
            if not hmac.compare_digest(_hash(row["salt"], code), row["code"]):
                left = CODE_TRIES - self.db.one("SELECT tries FROM outbound_requests WHERE id=?", (row["id"],))["tries"]
                if left <= 0:
                    self.db.x("DELETE FROM outbound_requests WHERE id=?", (row["id"],))
                return {"error": "wrong", "left": max(0, left)}
            return self._open_session(row)

    def _open_session(self, row):
        now, session = self.now(), secrets.token_urlsafe(18)
        name, hours = row["name"], self.cfg["session_hours"]
        # The owner may have declined it, or revoked the worker, from another process since the row was read.
        if not self.db.atomic([("DELETE FROM outbound_requests WHERE id=?", (row["id"],))])[0]:
            raise wire.Refused
        if row["repos"] is None and not self.db.one("SELECT 1 FROM outbound_workers WHERE name=? AND key=?", (row["name"], row["key"])):
            raise wire.Refused  # revoked meanwhile
        writes = []
        if row["repos"] is not None:
            writes += [("INSERT INTO outbound_workers VALUES(?,?,?)", (name, row["key"], now)),
                       ("""INSERT INTO machines(name,kind,host,arch,slots,class,allowed,enabled)
                           VALUES(?,?,?,?,1,'opportunistic',?,0)""", (name, KIND, KIND, row["arch"], row["repos"]))]
        # An earlier start may still be running a job, for example in a second copy. It is told to stop, and the slot stays
        # taken until it confirms or CONTROLLER_GIVE_UP_S has passed.
        writes += [("UPDATE outbound_sessions SET expires=0 WHERE name=?", (name,)),
                   (f"""UPDATE outbound_leases SET state='stopping', changed=?
                        WHERE name=? AND state IN {ACTIVE} AND state!='stopping'""", (now, name)),
                   ("""INSERT INTO outbound_sessions(id,name,session_key,box_key,arch,version,image,started,expires,seen)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (session, name, row["session_key"], row["box_key"], row["arch"], row["version"], row["image"], now,
                     now + hours * 3600, now)),
                   ("UPDATE machines SET online=1, last_seen=?, arch=? WHERE name=?", (now, row["arch"], name))]
        try:
            with self.db.transaction() as c:
                before = machine_history.read(c, name)
                for sql, args in writes:
                    c.execute(sql, args)
                after = machine_history.read(c, name)
                machine_history.record(c, name, "outbound-add" if before is None else "outbound-session",
                                       before, after, actor=name, source="outbound", ts=now)
        except sqlite3.IntegrityError:
            raise wire.Refused from None  # the name was taken while this request waited
        self._expect(("session", session), ("hello", row["key"]))
        self._wake()
        for kind in ("outbound-second-start", "outbound-code"):
            self.db.resolve_alert(kind, name)
        return {"session": session, "name": name, "expires_in": hours * 3600}

    def _poll(self, message, session):
        """Wait up to POLL_S for something the worker should do: start one runner, stop it, or end the session."""
        if type(message["busy"]) is not bool or type(message["seq"]) is not int or not 0 < message["seq"] < 2**53:
            raise wire.Refused
        # A busy worker asks more often, so it can report the end of its job soon after it happens.
        deadline = time.monotonic() + (wire.BUSY_POLL_S if message["busy"] else wire.POLL_S)
        mine = object()
        with self._lock:
            # A poll held up on the way may arrive after a newer one. What it says about the worker is out of date.
            if not self.db.atomic([("UPDATE outbound_sessions SET busy=?, seq=? WHERE id=? AND seq<?",
                                    (int(message["busy"]), message["seq"], session["id"], message["seq"]))])[0]:
                return {}
            self._polls[session["id"]] = mine
            self._heard(session)
        while True:
            with self._lock:
                if self._polls.get(session["id"]) is not mine:
                    return {}
                answer = self._next(session["id"], message["busy"])
            left = deadline - time.monotonic()
            if answer is not None or left <= 0:
                return answer or {}
            with self.changed:
                self.changed.wait(min(left, 1))

    def _heard(self, session):
        now = self.now()
        self.db.atomic([("UPDATE outbound_sessions SET seen=? WHERE id=?", (now, session["id"])),
                        ("""UPDATE machines SET last_seen=?, online=1 WHERE name=? AND EXISTS (
                            SELECT 1 FROM outbound_sessions WHERE id=? AND expires>?)""",
                         (now, session["name"], session["id"], now))])

    def _next(self, session, busy):
        row = self.db.one("SELECT * FROM outbound_sessions WHERE id=?", (session,))
        if not row:
            return {"end": "replaced"}
        lease = self.db.one(f"SELECT * FROM outbound_leases WHERE session=? AND state IN {ACTIVE}", (session,))
        if lease and lease["state"] == "stopping":
            if not busy:
                self._end(lease["id"])
                return None
            return {"stop": lease["id"]}
        if lease and lease["state"] == "running" and not busy:
            self._end(lease["id"])  # the worker's 'done' was lost
            return None
        # A job that is running may finish after the session has ended; no new one starts.
        if row["expires"] <= self.now():
            if row["expires"] == 0 and self.session(row["name"]):
                return {"end": "replaced"}
            return None if lease and lease["state"] == "running" else {"end": "expired"}
        if lease and lease["state"] == "offered" and not busy:
            box = self._boxes.get(lease["id"])
            if box is None:
                self._end(lease["id"], failed=True)  # the controller restarted and no longer has it
            elif self._move(lease["id"], "offered", "sent"):
                self._boxes.pop(lease["id"], None)
                return {"start": lease["id"], "box": box}
        return None

    def _got(self, message, session):
        lease = _text(message["lease"], wire.ID)
        with self._lock:
            self._heard(session)
            # Not after the session has ended: an expired session starts no new job, however late the receipt arrives.
            moved = self.db.atomic([("""UPDATE outbound_leases SET state='running', changed=? WHERE id=? AND session=? AND state='sent'
                                        AND EXISTS (SELECT 1 FROM outbound_sessions WHERE id=? AND expires>?)""",
                                     (self.now(), lease, session["id"], session["id"], self.now()))])[0]
        return {"run": bool(moved)}

    def _done(self, message, session):
        lease, usage = _text(message["lease"], wire.ID), _text(message["usage"], r"[ -~]{0,512}")
        # Only a job that is still open needs the "mode" lock, which changes of settings and mode wait for.
        if not self.db.one(f"SELECT 1 FROM outbound_leases WHERE id=? AND name=? AND state IN {ACTIVE}", (lease, session["name"])):
            with self._lock:
                self._heard(session)
            return {}
        # "mode" keeps out a revoke from another process between reading the session and ending the lease.
        with self.db.operation("mode"), self._lock:
            self._heard(session)
            # A new start may end the job of an earlier start of the same worker: only that worker's volume knows the ID.
            if self.db.one("SELECT 1 FROM outbound_leases WHERE id=? AND name=?", (lease, session["name"])):
                current = self.db.one("SELECT expires FROM outbound_sessions WHERE id=?", (session["id"],))
                self._end(lease, usage=usage if current and current["expires"] else "")  # 0: revoked or replaced: not kept
        return {}


class OutboundBackend(WorkerBackend):
    kind = KIND
    measures_headroom = False  # one job at a time; the worker reports nothing about its host
    link = None  # set by the engine before use

    def _session(self):
        session = self.link and self.link.session(self.m["name"])
        if not session:
            raise RuntimeError("the worker is not connected")
        return session

    def check_connection(self):
        return "ready" if self.link and self.link.session(self.m["name"]) else "unreachable"

    def ping(self):
        try:
            return True, f"{KIND}|{self._session()['arch']}"
        except RuntimeError as error:
            return False, str(error)

    def capacity(self):
        return None

    def list(self):
        if not self.link:
            raise RuntimeError("outbound workers are turned off")
        return self.link.runners(self.m["name"])

    def workspace(self):
        return "memory"

    def start(self, name, repo, jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
        validate_runner_config(self.cfg)
        session = self._session()
        if not isinstance(jit, str) or not jit or any(ch.isspace() for ch in jit):
            raise ValueError("invalid runner bootstrap response")
        if session["image"] != self.cfg["image"].rpartition("@")[2]:
            raise RuntimeError("the worker runs a different runner image; update its Compose file")

        def open_gate():
            self.link.offer(self.m["name"], session["id"], name, jit, (on_failure, on_exit, on_output))
        if on_spawn is None:
            open_gate()
        else:
            on_spawn(open_gate)

    def stop(self, name):
        if not self.link:
            raise RuntimeError("outbound workers are turned off")
        self.link.stop(name)


BACKENDS[KIND] = OutboundBackend


# --- the worker API -------------------------------------------------------------------------------------------------
def make_handler(link, stopping=lambda: False):
    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version = "cipool", ""
        timeout = REQUEST_S

        def setup(self):
            super().setup()
            # `timeout` covers one read; this covers the whole request, so a slow sender cannot hold a connection.
            self._limit = threading.Timer(REQUEST_S, self._too_slow)
            self._limit.daemon = True
            self._limit.start()

        def _too_slow(self):
            try:
                self.connection.shutdown(socket.SHUT_RD)
            except OSError:
                pass

        def finish(self):
            self._limit.cancel()
            super().finish()

        def log_message(self, *args):
            pass

        def _answer(self, status, body=b"{}", signature=None):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if signature:
                self.send_header("Cipool-Signature", signature)
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_GET(self):
            self._answer(404)

        def do_POST(self):
            # Everything that is not a valid message gets the same answer, so a stranger learns nothing from it.
            try:
                size = self.headers.get("Content-Length") or ""
                if (stopping() or not self.path.startswith(wire.PREFIX) or not re.fullmatch(r"[0-9]{1,5}", size)
                        or int(size) > wire.MAX_BODY):
                    raise wire.Refused
                body = self.rfile.read(int(size))
                if len(body) != int(size):
                    raise wire.Refused
                self._limit.cancel()
                reply, signature = link.handle(self.path[len(wire.PREFIX):], self.headers, body)
            except (wire.Refused, TimeoutError, RecursionError):
                return self._answer(404)
            except sqlite3.Error:
                return self._answer(503)
            self._answer(200, reply, signature)
    return Handler


class WorkerServer(ThreadingHTTPServer):
    """A fixed number of connections at a time, so strangers cannot use up the controller's threads."""
    daemon_threads = True

    def __init__(self, *args):
        self._free = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self._free.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._free.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._free.release()

    def handle_error(self, request, client_address):
        pass  # a worker or stranger that hangs up is routine
