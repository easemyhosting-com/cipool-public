"""Attributed history of worker configuration and lifecycle changes.

Each row records the tracked machine fields an action changed, old and new, with the actor and source. Callers run
the write and this insert in one database transaction, so a refused or rolled-back write leaves no history.
"""
import getpass, hashlib, json, re, time

# Configuration and lifecycle fields worth attributing. Probe readings, heartbeats, failure backoff and online status
# change on every tick and are deliberately excluded, so automatic passes do not flood this history.
TRACKED = (
    "kind", "host", "ssh_user", "node_id", "os", "arch", "enabled", "slots", "class", "extra_labels",
    "allowed", "health_override", "ever_enabled", "container_runtime", "backend", "tags",
    "reserve_cpus", "reserve_memory", "accepts",
)

_ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@%+-]{0,253}")
_ACTION = re.compile(r"[a-z][a-z0-9-]{0,39}")
_SOURCE = re.compile(r"[a-z][a-z0-9-]{0,19}")


def safe_actor(value, fallback="local"):
    """A single bounded actor token: no whitespace, control characters or empty text."""
    if isinstance(value, str):
        text = value.strip()
        if _ACTOR.fullmatch(text):
            return text
    return fallback


def _safe_token(value, pattern, fallback):
    return value if isinstance(value, str) and pattern.fullmatch(value) else fallback


def cli_actor():
    """The local operator's OS login as the CLI actor, or local when it cannot be read."""
    try:
        login = getpass.getuser()
    except Exception:  # no username in the environment or password database
        login = ""
    return safe_actor(login, "local")


def _backend(value):
    """The stored Kubernetes backend without its kubeconfig path. A short hash detects a path change."""
    if not isinstance(value, str) or not value:
        return value
    try:
        data = json.loads(value)
    except ValueError:
        return "<invalid>"
    if not isinstance(data, dict):
        return "<invalid>"
    safe = dict(data)
    path = safe.get("kubeconfig")
    if isinstance(path, str) and path:
        safe["kubeconfig"] = "sha256:" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
    elif "kubeconfig" in safe:
        safe["kubeconfig"] = None
    return json.dumps(safe, sort_keys=True)


def state(row):
    """The tracked fields of a machine row as JSON-safe values, or None when there is no row."""
    if row is None:
        return None
    keys = row.keys() if hasattr(row, "keys") else ()
    out = {}
    for field in TRACKED:
        value = row[field] if field in keys else None
        out[field] = _backend(value) if field == "backend" else value
    return out


def diff(before, after):
    """Changed tracked fields as {field: {"old": old, "new": new}}.

    A created machine records every tracked field as old null; a removal records every field as new null.
    """
    old, new = state(before), state(after)
    if old is None and new is None:
        return {}
    changes = {}
    if old is None:
        for field in TRACKED:
            changes[field] = {"old": None, "new": new[field]}
    elif new is None:
        for field in TRACKED:
            changes[field] = {"old": old[field], "new": None}
    else:
        for field in TRACKED:
            if old.get(field) != new.get(field):
                changes[field] = {"old": old.get(field), "new": new.get(field)}
    return changes


def read(c, name):
    """One machine row inside `c`'s transaction, as a plain dict, or None."""
    row = c.execute("SELECT * FROM machines WHERE name=?", (name,)).fetchone()
    return dict(row) if row is not None else None


def record(c, name, action, before, after, *, actor="controller", source="controller", ts=None):
    """Insert a history row on `c` when tracked fields changed. Returns True when a row was recorded.

    Pass the actual before and after machine rows from the same transaction. An empty diff records nothing.
    """
    changes = diff(before, after)
    # Opening a session replaces credentials and revocation destroys them, even on a disabled
    # worker. Keep that lifecycle evidence without recording key material or routine heartbeats.
    if not changes and action not in ("outbound-session", "outbound-revoke"):
        return False
    c.execute("INSERT INTO machine_changes(ts,machine,action,actor,source,changes) VALUES(?,?,?,?,?,?)",
              (time.time() if ts is None else ts, name, _safe_token(action, _ACTION, "change"),
               safe_actor(actor, "controller"), _safe_token(source, _SOURCE, "controller"),
               json.dumps(changes, sort_keys=True)))
    return True


def mutate(db, name, action, work, *, actor="controller", source="controller", ts=None):
    """Run `work(connection)` and record the tracked machine change for `name` in one immediate transaction."""
    with db.transaction() as c:
        before = read(c, name)
        result = work(c)
        if result:
            after = read(c, name)
            record(c, name, action, before, after, actor=actor, source=source, ts=ts)
        return result


def recent(db, machine=None, limit=50):
    """Newest machine changes first, with the stored JSON diff decoded."""
    limit = max(1, min(int(limit), 500))
    args = []
    where = ""
    if machine is not None:
        where = " WHERE machine=?"
        args.append(machine)
    args.append(limit)
    rows = db.q("SELECT id,ts,machine,action,actor,source,changes FROM machine_changes" + where +
                " ORDER BY id DESC LIMIT ?", tuple(args))
    for row in rows:
        try:
            row["changes"] = json.loads(row["changes"])
        except (TypeError, ValueError):
            row["changes"] = {}
    return rows
