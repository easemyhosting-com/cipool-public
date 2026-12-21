"""Optional outbound merge publisher. One consumer in the single controller."""

import hmac
import http.client
import json
import logging
import random
import re
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .github import NotSent, _DeadlineConnection, ts

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)
LOG.addHandler(logging.StreamHandler())
LOG.propagate = False
PATH = "/v1/merges"
MAX_ATTEMPTS = 8


def configuration(section):
    targets = {}
    for item in section.get("repositories", []):
        if item.get("enabled") is not True:
            continue
        project, repo, base = item["project"], item["repo"], item["base"]
        if (
            not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", project)
            or len(project) > 128
            or not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", repo)
            or repo.split("/")[1] in (".", "..")
            or not isinstance(base, str)
            or not base.strip()
            or project in targets
        ):
            raise ValueError("Invalid Demo Lab mapping")
        targets[project] = (repo, base)
    if not targets:
        return None
    origin = section["origin"]
    url = urlsplit(origin)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.port == 0
        or url.netloc.endswith(":")
        or re.search(r"[?#\\\s%\x00-\x1f\x7f]", origin)
    ):
        raise ValueError("Invalid Demo Lab HTTPS origin")
    key = Path(section["producer_key_file"]).read_bytes()
    if len(key) < 32:
        raise ValueError("Invalid Demo Lab key")
    return targets, url, key


def enqueue(db, targets, project, pr, now):
    target = targets.get(project)
    base = pr.get("base") or {}
    repo = (base.get("repo") or {}).get("full_name", "")
    if not target or target[0].lower() != repo.lower():
        LOG.warning("publish_skipped_unconfigured")
        return
    if (
        base.get("ref") != target[1]
        or pr.get("state") != "closed"
        or pr.get("draft") is not False
        or not pr.get("merged_at")
        or pr.get("merged", True) is not True
    ):
        return
    number = pr["number"]
    if type(number) is not int or number < 1:
        raise ValueError("Invalid PR number")
    LOG.info("merge_event_seen project=%s repo=%s pr=%d", project, target[0], number)
    sha = pr.get("merge_commit_sha")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-fA-F]{40}", sha) or sha == "0" * 40:
        LOG.error("publish_terminal_failure project=%s pr=%d missing_merge_sha", project, number)
        db.raise_alert("demo-sha", f"{project}/{number}", f"Invalid merge SHA for {project} PR {number}")
        return
    if db.x(
        """INSERT INTO demo_merges(project,repo,merge_sha,pr,base,merged_at,next_attempt_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(project,merge_sha) DO NOTHING""",
        (project, target[0], sha.lower(), number, target[1], pr["merged_at"], now),
    ):
        LOG.info("publish_enqueued project=%s merge_sha=%s", project, sha.lower())
    db.resolve_alert("demo-sha", f"{project}/{number}")


def poll(engine, targets, project, stopped):
    repo, base = targets[project]
    owner = repo.split("/")[0]
    db, now = engine.db, engine.now()
    scope = json.dumps([project, repo, base])
    # Persist activation before the first read. Never backfill older PRs on a later edit.
    activation = "demo-start:" + scope
    if db.get(activation) is None:
        db.put(activation, int(now))
    start = int(db.get(activation))
    cursor = "demo-through:" + scope
    cutoff = max(start, int(db.get(cursor, start)) - 600)
    engine.gh.require_private_repo(owner, repo, deadline=time.monotonic() + 30)
    # GitHub's list endpoint supplies merged_at (null for unmerged closes), not the detail-only merged flag.
    for page in range(1, 101):
        if stopped():
            return
        query = urlencode(
            {
                "state": "closed",
                "base": base,
                "sort": "updated",
                "direction": "desc",
                "per_page": 100,
                "page": page,
            }
        )
        status, rows = engine.gh.request(
            owner, "GET", f"/repos/{repo}/pulls?{query}", backoff="ledger", deadline=time.monotonic() + 30
        )
        if status != 200 or not isinstance(rows, list):
            raise ValueError("Incomplete PR page")
        for pr in rows:
            if ts(pr["updated_at"]) < cutoff:
                break
            if pr.get("merged_at") and ts(pr["merged_at"]) >= start:
                enqueue(db, targets, project, pr, now)
        else:
            if len(rows) == 100:
                continue
        db.put(cursor, int(now))
        return
    raise ValueError("PR scan exceeded page limit")


def post(url, key, row, now):
    body = json.dumps({k: row[k] for k in ("project", "repo", "merge_sha")}, separators=(",", ":")).encode()
    stamp = str(int(now))
    signed = f"POST\n{PATH}\n{stamp}\n".encode() + body
    headers = {
        "Content-Type": "application/json",
        "X-Demo-Timestamp": stamp,
        "X-Demo-Signature": "sha256=" + hmac.digest(key, signed, "sha256").hex(),
    }
    client = _DeadlineConnection(
        url.hostname, port=url.port, deadline=time.monotonic() + 10, before_send=None, cap=10
    )
    try:
        client.request("POST", PATH, body, headers)
        with client.getresponse() as response:
            status = response.status
            if status not in (200, 201):
                return status, "http"
            expected = response.length
            raw = response.read(4097)
    finally:
        client.close()
    if expected is not None and len(raw) < min(4097, expected):
        raise http.client.IncompleteRead(raw)
    if len(raw) > 4096:
        return status, "invalid_ack"
    try:
        result = json.loads(raw.decode())
    except (ValueError, RecursionError):
        return status, "invalid_ack"
    if (
        isinstance(result, dict)
        and result.get("project") == row["project"]
        and result.get("event") == row["merge_sha"]
        and result.get("deduplicated") is (status == 200)
    ):
        return status, None
    return status, "invalid_ack"


def deliver(engine, targets, url, key, stopped):
    db = engine.db
    for project, (repo, base) in targets.items():
        rows = db.q(
            """SELECT * FROM demo_merges WHERE project=? AND repo=? AND base=?
                       AND next_attempt_at<=? ORDER BY next_attempt_at LIMIT 20""",
            (project, repo, base, engine.now()),
        )
        for row in rows:
            if stopped():
                return
            identity = project, row["merge_sha"]
            attempt = row["attempts"]
            if attempt >= MAX_ATTEMPTS:
                status, error = None, "interrupted"
            else:
                attempt += 1
                # A crash after sending leaves the same event due for idempotent replay.
                db.x(
                    "UPDATE demo_merges SET attempts=?,error='sending' WHERE project=? AND merge_sha=?",
                    (attempt, *identity),
                )
                try:
                    status, error = post(url, key, row, engine.now())
                except (OSError, NotSent, http.client.HTTPException):
                    status, error = None, "network"
            now = engine.now()
            due = None
            if not error:
                event = "publish_success_new" if status == 201 else "publish_success_deduped"
            elif (status in (None, 429) or 500 <= status < 600) and attempt < MAX_ATTEMPTS:
                event = "publish_retryable_failure"
                due = now + min(3600, 60 * 2 ** (attempt - 1)) * random.uniform(0.5, 1)
            else:
                event = "publish_terminal_failure"
            db.x(
                """UPDATE demo_merges SET last_status=?,error=?,next_attempt_at=?,published_at=?
                    WHERE project=? AND merge_sha=?""",
                (status, error, due, None if error else now, *identity),
            )
            LOG.log(
                logging.ERROR if error else logging.INFO,
                "%s project=%s merge_sha=%s attempt=%d status=%s",
                event,
                *identity,
                attempt,
                status,
            )


def serve(engine, stop):
    try:
        config = configuration(engine.cfg["demo_lab"])
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        LOG.error("publish_terminal_failure invalid_configuration")
        return
    if not config:
        LOG.warning("publish_skipped_unconfigured")
        return
    targets, url, key = config
    while not stop.is_set():
        for project in targets:
            if stop.is_set():
                return
            try:
                poll(engine, targets, project, stop.is_set)
            except Exception:  # noqa: BLE001 - Isolate integrations without logging private exceptions.
                # Never print GitHub payloads, request headers or exception details.
                LOG.error("demo_poll_failed project=%s", project)
        try:
            deliver(engine, targets, url, key, stop.is_set)
        except Exception:  # noqa: BLE001 - Isolate integrations without logging private exceptions.
            LOG.error("demo_delivery_failed")
        stop.wait(60)
