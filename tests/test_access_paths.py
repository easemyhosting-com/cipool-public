"""Scoped collaborator invitations. SQLite and REST request encoding are real, GitHub is simulated."""
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import access, github
from cipool.github import GH, GHError, WriteRefused
from test_cipool import FakeTokens, add_repo, make_engine
from test_github_client import Loopback


READ = {"repo": "alice/api", "github_id": 101, "role": "read"}
WRITE = {"repo": "bob/worker", "github_id": 102, "role": "write"}
RECIPIENT = "main-user"


class InvitationGitHub:
    def __init__(self, db, fallback=None):
        self.fallback = fallback
        self.repos = {}
        for grant, owner_id, owner_type in ((READ, 10, "Organization"), (WRITE, 20, "User")):
            name = grant["repo"]
            if db.one("SELECT 1 FROM repos WHERE full_name=?", (name,)) is None:
                add_repo(db, name)
            db.x("UPDATE repos SET github_id=? WHERE full_name=?", (grant["github_id"], name))
            self.repos[name] = {"id": grant["github_id"], "full_name": name, "private": True, "archived": False, "visibility": "private",
                                "owner": {"id": owner_id, "login": name.split("/")[0], "type": owner_type}}
        db.x("UPDATE owners SET account_type='organization' WHERE login='alice'")
        self.recipient = {"id": 30, "login": RECIPIENT, "type": "User"}
        self.pending = {}
        self.permissions = {}
        self.permission_failures = {}
        self.write_responses = {}
        self.on_read = lambda: None
        self.on_write = lambda: None
        self.calls = []
        self.writes = []

    def reset(self):
        """Forget sent invitations and grants (test-only; the dashboard preview exposes it for Playwright retries)."""
        self.pending.clear()
        self.permissions.clear()
        self.calls.clear()
        self.writes.clear()

    def __call__(self, method, url, headers, raw_body):
        path = urlsplit(url).path
        self.calls.append((method, path))
        if method == "GET":
            self.on_read()
        if path == f"/users/{RECIPIENT}" and method == "GET":
            return self.reply(200, self.recipient)
        for name, repo in self.repos.items():
            base = f"/repos/{name}"
            if not path.startswith(base):
                continue
            assert headers["Authorization"] == "Bearer tok-" + name.split("/")[0]
            if path == base and method == "GET":
                return self.reply(200, repo)
            if path == base + "/invitations" and method == "GET":
                return self.reply(200, self.pending.get(name, []))
            if path == base + f"/collaborators/{RECIPIENT}/permission" and method == "GET":
                return self.reply(self.permission_failures.get(name, 200),
                                  self.permissions.get(name, {"permission": "none", "role_name": "none"}))
            if path == base + f"/collaborators/{RECIPIENT}" and method == "PUT":
                body = json.loads(raw_body) if raw_body else None
                self.writes.append((name, body))
                self.on_write()
                if name in self.write_responses:
                    response = self.write_responses[name]
                    if isinstance(response, Exception):
                        raise response
                    return self.reply(*response)
                invite = {"id": len(self.writes), "repository": repo, "invitee": self.recipient,
                          "permissions": "read" if body and body["permission"] == "pull" else "write"}
                self.pending.setdefault(name, []).append(invite)
                return self.reply(201, invite)
        if self.fallback is not None:
            return self.fallback(method, url, headers, raw_body)
        return self.reply(404, {})

    @staticmethod
    def reply(status, data):
        return status, {}, json.dumps(data).encode() if data is not None else b""


class Access(unittest.TestCase):
    def setUp(self):
        from cipool.db import DB

        self.db = DB(":memory:")
        self.addCleanup(self.db._mem.close)
        for owner in ("alice", "bob", RECIPIENT, "disabled"):
            self.db.x("INSERT INTO owners(login, enabled) VALUES(?,?)", (owner, owner != "disabled"))
        self.transport = InvitationGitHub(self.db)
        self.gh = GH(FakeTokens(), transport=self.transport)
        self.repos = self.transport.repos

    def preview(self, *grants):
        return access.preview(self.gh, self.db, RECIPIENT, list(grants))

    def test_preview_uses_default_deadline(self):
        started = time.monotonic()
        with patch.object(access, "_eligible", wraps=access._eligible) as eligible:
            self.preview(READ)
        deadline = eligible.call_args.kwargs["deadline"]
        self.assertGreaterEqual(deadline, started + access.MAX_PREVIEW_SECONDS)

    def test_candidates_exclude_nonadmitted_and_ineligible(self):
        for name, changes in (
            ("alice/disabled", "enabled=0"), ("alice/archive", "archived=1"), ("alice/public", "private=0"),
            ("alice/unavailable", "accessible=0"), ("alice/legacy", "github_id=NULL"),
            ("foreign/repo", "owner='alice'"), ("disabled/worker", "enabled=1"), ("main-user/self", "enabled=1"),
        ):
            add_repo(self.db, name)
            self.db.x(f"UPDATE repos SET github_id=201, {changes} WHERE full_name=?", (name,))
        self.assertEqual(access.candidates(self.db, "MAIN-USER")["repositories"], [
            {"repo": READ["repo"], "github_id": 101, "roles": ["read", "write"]},
            {"repo": WRITE["repo"], "github_id": 102, "roles": ["read", "write"]},
        ])
        for repo in ("alice/disabled", "alice/archive", "alice/public", "alice/unavailable",
                     "alice/legacy", "foreign/repo", "disabled/worker", "main-user/self", "alice/never"):
            with self.subTest(repo=repo), self.assertRaisesRegex((ValueError, GHError), "eligible|owner mismatch"):
                self.preview({"repo": repo, "role": "write"})
        self.assertEqual(self.transport.writes, [])
        self.assertTrue(all(method == "GET" for method, _ in self.transport.calls))

    def test_candidates_offer_read_when_owner_type_may_be_stale(self):
        self.db.x("UPDATE owners SET account_type='user' WHERE login='alice'")
        self.assertEqual(access.candidates(self.db, RECIPIENT)["repositories"][0], {
            "repo": READ["repo"], "github_id": 101, "roles": ["read", "write"],
        })
        self.assertEqual(self.preview(READ).grants[0].owner_type, "Organization")
        with self.assertRaisesRegex(ValueError, "write collaborator role"):
            self.preview(WRITE | {"role": "read"})

    def test_recipient_accepts_enterprise_managed_user_login(self):
        for login in ("Pool-Bot_SHORT-CODE", "A" * 37 + "_B"):
            with self.subTest(login=login):
                self.assertEqual(access.candidates(self.db, login)["recipient"], login.lower())

    def test_recipient_rejects_invalid_managed_user_logins(self):
        for login in ("pool-bot_example_1", "_example", "pool-bot_short--code", "a" * 38 + "_b"):
            with self.subTest(login=login), self.assertRaisesRegex(ValueError, "main_account"):
                access.candidates(self.db, login)

    def test_managed_user_owner_repositories_are_excluded_before_any_credential_lookup(self):
        # An EMU shortcode owner cannot be authenticated by the PAT or App lookups, so it must not be offered or previewed.
        name = "builder_example/private-tools"
        self.db.x("INSERT INTO owners(login, enabled) VALUES('builder_example', 1)")
        add_repo(self.db, name)
        self.db.x("UPDATE repos SET github_id=301 WHERE full_name=?", (name,))
        self.assertNotIn(name, [r["repo"] for r in access.candidates(self.db, RECIPIENT)["repositories"]])
        with patch.object(access, "_identity", side_effect=ValueError("checked live")) as identity:
            with self.assertRaisesRegex(ValueError, "owner/repository"):
                self.preview({"repo": name, "role": "write"})
        identity.assert_not_called()
        for repo in ("builder_example/private-tools", "_x/r", "a__b/r", "a" * 40 + "/r", "a" * 38 + "_b/r"):
            with self.subTest(repo=repo):
                self.assertIsNone(access.REPO.fullmatch(repo))
        self.assertIsNotNone(access.REPO.fullmatch("a" * 39 + "/r"))
        self.assertIsNotNone(access.RECIPIENT_LOGIN.fullmatch("builder_example"))
        self.assertEqual(self.transport.writes, [])

    def test_rejects_invalid_or_ambiguous_selections_before_any_writes(self):
        for selection in (None, [], [None], [{"repo": "alice/api"}],
                          [READ, READ], [READ | {"role": "admin"}], [READ | {"role": []}],
                          [READ | {"repo": []}], [READ | {"repo": "alice/.."}],
                          [READ | {"github_id": True}], [READ | {"github_id": 110}]):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                access.preview(self.gh, self.db, RECIPIENT, selection)
        with self.assertRaisesRegex(ValueError, f"Select 1 to {access.MAX_GRANTS}"):
            access.preview(self.gh, self.db, RECIPIENT, [READ] * (access.MAX_GRANTS + 1))
        for main in ("", "alice/path", None):
            with self.subTest(main=main), self.assertRaisesRegex(ValueError, "main_account"):
                access.candidates(self.db, main)
        with self.assertRaisesRegex(ValueError, "write collaborator role"):
            self.preview(WRITE | {"role": "read"})
        self.assertEqual(self.transport.writes, [])

    def test_repository_selection_is_case_insensitive_but_uses_the_stored_name(self):
        approved = self.preview({"repo": "ALICE/API", "github_id": 101, "role": "read"})
        self.assertEqual(approved.grants[0].repo, READ["repo"])
        self.assertEqual(self.transport.writes, [])
        self.db.x("INSERT INTO owners(login, enabled, account_type) VALUES('ALICE',1,'organization')")
        add_repo(self.db, "ALICE/API")
        self.db.x("UPDATE repos SET github_id=901 WHERE full_name='ALICE/API'")
        self.transport.repos["ALICE/API"] = self.transport.repos[READ["repo"]] | {
            "id": 901, "full_name": "ALICE/API",
        }
        with self.assertRaisesRegex(ValueError, "eligible"):
            self.preview({"repo": "alice/api", "role": "read"})

    def test_preview_database_read_respects_its_deadline(self):
        locked, release = threading.Event(), threading.Event()

        def hold_database_lock():
            with self.db._lock:
                locked.set()
                release.wait()

        holder = threading.Thread(target=hold_database_lock)
        failsafe = threading.Timer(2, release.set)  # a regression fails the test instead of hanging the suite
        failsafe.start()
        holder.start()
        try:
            self.assertTrue(locked.wait(1))
            before = time.monotonic()
            with self.assertRaisesRegex(GHError, "inventory could not be confirmed"):
                access.preview(self.gh, self.db, RECIPIENT, [READ], deadline=before + 0.03)
            self.assertLess(time.monotonic() - before, 0.15)
        finally:
            failsafe.cancel()
            release.set()
            holder.join(1)
            self.assertFalse(holder.is_alive())

    def test_database_query_execution_respects_deadline_and_clears_handler(self):
        started = time.monotonic()
        query = ("WITH RECURSIVE numbers(n) AS (VALUES(0) UNION ALL "
                 "SELECT n+1 FROM numbers WHERE n<100000000) SELECT sum(n) FROM numbers")
        with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted|deadline"):
            self.db.q(query, deadline=started + 0.02)
        self.assertLess(time.monotonic() - started, 0.5)
        # Use enough VM steps to invoke the progress handler if it was left installed.
        recovery_query = query.replace("100000000", "1000")
        self.assertEqual(self.db.q(recovery_query), [{"sum(n)": 500500}])

    def test_database_query_rechecks_deadline_after_fetch(self):
        # A short query finishes without invoking the progress handler.
        with patch("cipool.db.time.monotonic", side_effect=[0, 0, 0, 2]):
            with self.assertRaisesRegex(sqlite3.OperationalError, "query deadline reached"):
                self.db.q("SELECT 1", deadline=1)

    def test_database_scope_failure_preserves_earlier_invitation_results(self):
        approved = self.preview(READ, WRITE)
        with patch.object(access, "_in_scope", side_effect=[True, True, sqlite3.OperationalError("busy")]):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([result["outcome"] for result in results], ["invited", "skipped"])
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])

    def test_write_guard_blocks_updates_from_a_separate_database_connection(self):
        from cipool.db import DB

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cipool.db")
            writer = DB(path)
            separate = DB(path)
            started, finished, errors = threading.Event(), threading.Event(), []
            outside = sqlite3.connect(path, timeout=0, isolation_level=None)
            self.addCleanup(outside.close)

            def update():
                started.set()
                try:
                    separate.x("INSERT INTO settings(key,value) VALUES('guard-test','done')")
                except Exception as error:
                    errors.append(error)
                finally:
                    finished.set()

            with writer.write_guard():
                self.assertEqual(writer.q("SELECT value FROM settings WHERE key='guard-test'"), [])
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    outside.execute("BEGIN IMMEDIATE")
                thread = threading.Thread(target=update)
                thread.start()
                self.assertTrue(started.wait(2))
                self.assertFalse(finished.wait(0.1), "another connection wrote during the guarded send window")
            thread.join(3)
            self.assertTrue(finished.is_set())
            self.assertEqual(errors, [])
            self.assertEqual(writer.get("guard-test"), "done")

    def test_write_guard_waiting_for_another_writer_does_not_block_reads(self):
        from cipool.db import DB

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cipool.db")
            db = DB(path)
            outside = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(outside.close)
            outside.execute("BEGIN IMMEDIATE")
            entered, leave, errors, busy_retry = threading.Event(), threading.Event(), [], threading.Event()

            def guard():
                try:
                    with db.write_guard(timeout=2):
                        entered.set()
                        leave.wait(2)
                except Exception as error:
                    errors.append(error)

            thread = threading.Thread(target=guard)
            thread.start()
            try:
                with patch("cipool.db.time.sleep", side_effect=lambda _: busy_retry.set()):
                    self.assertTrue(busy_retry.wait(2), "guard did not retry the held SQLite write lock")
                self.assertFalse(entered.is_set())
                before = time.monotonic()
                self.assertEqual(db.q("SELECT 1 AS one"), [{"one": 1}])
                self.assertLess(time.monotonic() - before, 0.5)
                outside.execute("ROLLBACK")
                self.assertTrue(entered.wait(1.5))
            finally:
                leave.set()
                thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_write_guard_rolls_back_if_lock_arrives_after_deadline(self):
        from cipool.db import DB

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cipool.db")
            db = DB(path)
            outside = sqlite3.connect(path, timeout=0, isolation_level=None)
            self.addCleanup(outside.close)
            # The guard computes a deadline at 11, checks it twice before BEGIN, then sees 12 after acquisition.
            with patch("cipool.db.time.monotonic", side_effect=[10, 10, 10, 12]):
                with self.assertRaisesRegex(sqlite3.OperationalError, "timed out"):
                    with db.write_guard(timeout=1):
                        self.fail("an expired guard must not be yielded")
            outside.execute("BEGIN IMMEDIATE")
            outside.execute("ROLLBACK")
            db.close()

    def test_preview_and_apply_uses_only_approved_roles_and_repositories(self):
        approved = self.preview(WRITE, READ)
        self.assertEqual(approved.display(), {"recipient": RECIPIENT, "grants": [
            {"repo": WRITE["repo"], "role": "write"}, {"repo": READ["repo"], "role": "read"},
        ]})
        self.assertEqual(self.transport.writes, [])
        results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [(WRITE["repo"], None), (READ["repo"], {"permission": "pull"})])
        self.assertEqual(results, [
            {"repo": WRITE["repo"], "role": "write", "outcome": "invited", "invitation": 1},
            {"repo": READ["repo"], "role": "read", "outcome": "invited", "invitation": 2},
        ])
        with self.assertRaisesRegex(access.ScopeChanged, "pending invitation"):
            access.apply(self.gh, self.db, RECIPIENT, approved)

    def test_apply_deadline_skips_remaining_invitations(self):
        approved = self.preview(READ, WRITE)
        now = [100.0]
        self.transport.on_write = lambda: now.__setitem__(0, now[0] + access.apply_seconds(2) + 1)
        with patch("cipool.access.time.monotonic", side_effect=lambda: now[0]):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([result["outcome"] for result in results], ["invited", "skipped"])
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])
        self.assertIn(f"{access.apply_seconds(2)}-second time limit", results[1]["detail"])

    def test_apply_deadline_during_pre_send_check_sends_nothing(self):
        approved = self.preview(READ)
        now = [100.0]
        calls = [0]

        def stopping():
            calls[0] += 1
            if calls[0] == 2:
                now[0] += 76
            return False

        with patch("cipool.access.time.monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                access.apply(self.gh, self.db, RECIPIENT, approved, stopping=stopping)
        self.assertEqual(self.transport.writes, [])

    def test_apply_reserves_time_for_transmission_response_and_confirmation(self):
        approved = self.preview(READ, WRITE)
        now = [0]
        self.transport.on_write = lambda: now.__setitem__(0, access.apply_seconds(2) - github.write_budget_seconds())
        with patch("cipool.access.time.monotonic", side_effect=lambda: now[0]):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in results], ["invited", "skipped"])
        self.assertIn("40 seconds remaining", results[1]["detail"])
        self.assertEqual([name for name, _ in self.transport.writes], [READ["repo"]])

    def test_final_checks_use_cutoff_that_preserves_the_next_send_reserve(self):
        approved = self.preview(READ)
        start = 100.0
        limit = access.apply_seconds(1)
        cutoff = start + limit - github.write_budget_seconds() - access.CONFIRM_SECONDS
        now = [start]
        observed_deadlines = []

        def identity(_gh, _repo, _owner, _github_id, _recipient, *, deadline=None):
            observed_deadlines.append(deadline)
            now[0] = cutoff + 0.001
            if now[0] >= deadline:
                raise GHError(0, "final read reserve expired")
            return approved.grants[0].owner_id, approved.grants[0].owner_type, approved.recipient_id

        with (patch("cipool.access.time.monotonic", side_effect=lambda: now[0]),
              patch.object(access, "preview", return_value=approved),
              patch.object(access, "_in_scope", return_value=True),
              patch.object(access, "_identity", side_effect=identity),
              patch.object(access, "_check_no_access"),
              patch.object(access, "_private_repo"),
              patch.object(self.gh, "invite_collaborator") as invite):
            with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                access.apply(self.gh, self.db, RECIPIENT, approved)

        self.assertEqual(observed_deadlines, [cutoff])
        invite.assert_not_called()

    def add_org_repositories(self, count):
        """Admit `count` more repositories in the alice organization; returns their read selections."""
        grants = []
        for index in range(count):
            name, github_id = f"alice/extra{index}", 201 + index
            add_repo(self.db, name)
            self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (github_id, name))
            self.repos[name] = self.repos[READ["repo"]] | {"id": github_id, "full_name": name}
            grants.append({"repo": name, "github_id": github_id, "role": "read"})
        return grants

    def test_full_batch_with_one_second_requests_sends_every_invitation(self):
        grants = [READ] + self.add_org_repositories(access.MAX_GRANTS - 1)
        now = [100.0]
        self.transport.on_read = lambda: now.__setitem__(0, now[0] + 1)  # every GitHub read takes one second
        sent_at = []
        def send():
            sent_at.append(now[0])
            now[0] += 1

        self.transport.on_write = send
        with patch("cipool.access.time.monotonic", side_effect=lambda: now[0]):
            approved = self.preview(*grants)
            self.assertEqual(len(approved.grants), access.MAX_GRANTS)
            started = now[0]
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        # The preflight makes four reads per repository and the first grant five more before its send.
        self.assertEqual(sent_at[0], started + 4 * access.MAX_GRANTS + 5)
        self.assertEqual([row["outcome"] for row in results], ["invited"] * access.MAX_GRANTS)
        self.assertLessEqual(access.apply_seconds(access.MAX_GRANTS), 120 - 5, "dashboard apply request timeout")

    def test_full_batch_with_one_second_direct_grant_checks_fits_apply_budget(self):
        grants = [READ] + self.add_org_repositories(access.MAX_GRANTS - 1)
        approved = self.preview(*grants)
        now = [100.0]
        self.transport.on_read = lambda: now.__setitem__(0, now[0] + 1)
        for grant in grants:
            self.transport.write_responses[grant["repo"]] = (204, None)

        def grant_directly():
            name = self.transport.writes[-1][0]
            self.transport.permissions[name] = {
                "permission": "read", "role_name": "read",
                "user": {"id": 30, "permissions": {"push": False}},
            }
            now[0] += 1

        self.transport.on_write = grant_directly
        with patch("cipool.access.time.monotonic", side_effect=lambda: now[0]):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in results], ["granted"] * access.MAX_GRANTS)
        self.assertEqual(len(self.transport.writes), access.MAX_GRANTS)
        self.assertLessEqual(now[0] - 100.0, access.apply_seconds(access.MAX_GRANTS))

    def test_apply_budget_stops_a_runaway_preflight(self):
        grants = [READ] + self.add_org_repositories(access.MAX_GRANTS - 1)
        approved = self.preview(*grants)
        now = [100.0]
        self.transport.on_read = lambda: now.__setitem__(0, now[0] + 10)  # every GitHub read takes ten seconds
        with patch("cipool.access.time.monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [])
        # The preflight gave up at its own deadline, which leaves the first grant's checks and its send reserve.
        preflight_limit = (access.apply_seconds(access.MAX_GRANTS) - github.write_budget_seconds()
                           - access.CONFIRM_SECONDS - access.FINAL_CHECK_SECONDS)
        self.assertLessEqual(now[0], 100 + preflight_limit + 10)

    def test_organization_can_select_write_explicitly(self):
        approved = self.preview(READ | {"role": "write"})
        access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "push"})])

    def test_remote_drift_on_last_repo_aborts_all_writes(self):
        remote = self.repos[WRITE["repo"]]
        for field, value in (("id", 103), ("private", False), ("archived", True), ("visibility", "internal"),
                             ("full_name", "bob/renamed"), ("owner", {"id": 90, "login": "foreign", "type": "User"}),
                             ("owner", dict(remote["owner"], id=90)),
                             ("owner", dict(remote["owner"], type="Organization")),
                             ("owner", dict(remote["owner"], type="Unknown"))):
            with self.subTest(field=field, value=value):
                approved = self.preview(READ, WRITE)
                old = remote[field]
                remote[field] = value
                with self.assertRaisesRegex(access.ScopeChanged, "scope"):
                    access.apply(self.gh, self.db, RECIPIENT, approved)
                remote[field] = old
        self.assertEqual(self.transport.writes, [])

    def test_missing_or_unknown_visibility_refuses_preview_and_apply(self):
        remote = self.repos[WRITE["repo"]]
        for value in (None, "internal", "unknown"):
            with self.subTest(visibility=value):
                approved = self.preview(READ, WRITE)
                if value is None:
                    del remote["visibility"]  # private: true without a visibility field
                else:
                    remote["visibility"] = value
                with self.assertRaisesRegex(ValueError, "is not private"):
                    self.preview(READ, WRITE)
                with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                    access.apply(self.gh, self.db, RECIPIENT, approved)
                remote["visibility"] = "private"
        self.assertEqual(self.transport.writes, [])

    def test_visibility_change_after_permission_check_refuses_the_write(self):
        permission = f"/collaborators/{RECIPIENT}/permission"
        for changed, outcomes in ((READ["repo"], None), (WRITE["repo"], ["invited", "skipped"])):
            with self.subTest(changed=changed):
                self.transport.reset()
                approved = self.preview(READ, WRITE)
                paths, permission_reads = [], [0]

                def transport(method, url, headers, body, changed=changed):
                    path = urlsplit(url).path
                    previous = paths[-1] if paths else None
                    paths.append(path)
                    if path.endswith(permission):
                        permission_reads[0] += 1
                    # Apply's own preflight reads two permissions; later ones are the per-grant checks.
                    if (method == "GET" and path == f"/repos/{changed}" and permission_reads[0] > 2
                            and previous == f"/repos/{changed}{permission}"):
                        return self.transport.reply(200, self.repos[changed] | {"visibility": "internal"})
                    return self.transport(method, url, headers, body)

                self.gh.transport = transport
                if outcomes is None:
                    with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent.*not private"):
                        access.apply(self.gh, self.db, RECIPIENT, approved)
                    self.assertEqual(self.transport.writes, [])
                else:
                    results = access.apply(self.gh, self.db, RECIPIENT, approved)
                    self.assertEqual([row["outcome"] for row in results], outcomes)
                    self.assertIn("not private", results[1]["detail"])
                    self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])
                self.gh.transport = self.transport

    def test_local_drift_aborts_whole_batch(self):
        for field, value in (("enabled", 0), ("accessible", 0), ("private", 0), ("archived", 1), ("github_id", 800)):
            with self.subTest(field=field):
                approved = self.preview(READ, WRITE)
                original = self.db.one(f"SELECT {field} FROM repos WHERE full_name=?", (WRITE["repo"],))[field]
                self.db.x(f"UPDATE repos SET {field}=? WHERE full_name=?", (value, WRITE["repo"]))
                with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                    access.apply(self.gh, self.db, RECIPIENT, approved)
                self.db.x(f"UPDATE repos SET {field}=? WHERE full_name=?", (original, WRITE["repo"]))
        approved = self.preview(READ)
        self.db.x("UPDATE owners SET enabled=0 WHERE login='alice'")
        with self.assertRaises(access.ScopeChanged):
            access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [])

    def test_recipient_identity_and_permission_changes_refuse_writes(self):
        approved = self.preview(READ, WRITE)
        for data in ({"id": 31}, {"type": "Organization"}, {"login": "renamed"}, {"id": True}, {"id": 0}):
            with patch.dict(self.transport.recipient, data), self.assertRaises(access.ScopeChanged):
                access.apply(self.gh, self.db, RECIPIENT, approved)
        with self.assertRaises(access.ScopeChanged):
            access.apply(self.gh, self.db, "other-user", approved)
        self.transport.permissions[WRITE["repo"]] = {
            "permission": "read", "role_name": "read", "user": {"id": self.transport.recipient["id"]},
        }
        with self.assertRaisesRegex(access.ScopeChanged, "already has access"):
            access.apply(self.gh, self.db, RECIPIENT, approved)
        with patch.object(self.gh, "collaborator_recipient_id", side_effect=[30, 31]):
            with self.assertRaisesRegex(ValueError, "conflicting recipient"):
                self.preview(READ, WRITE)
        self.assertEqual(self.transport.writes, [])

    def test_preview_checks_pending_invitations_before_effective_permission(self):
        paths = []

        def record(method, url, headers, body):
            paths.append(urlsplit(url).path)
            return self.transport(method, url, headers, body)

        self.gh.transport = record
        self.preview(READ)
        base = f"/repos/{READ['repo']}"
        self.assertEqual(paths[-2:], [f"{base}/invitations", f"{base}/collaborators/{RECIPIENT}/permission"])

    def test_effective_permission_without_a_role_name_refuses_preview_and_apply(self):
        approved = self.preview(READ, WRITE)
        self.transport.permissions[WRITE["repo"]] = {"permission": "read", "role_name": "none", "user": {"id": 30}}
        with self.assertRaisesRegex(GHError, "did not confirm the collaborator permission"):
            self.preview(READ, WRITE)
        with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
            access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [])

    def test_pending_checks_and_no_permission_to_preview(self):
        repo = READ["repo"]
        self.transport.pending[repo] = [{"invitee": {"id": 30}, "expired": True}, {"invitee": {"id": 31}}]
        self.preview(READ)
        self.transport.pending[repo].append({"invitee": None})
        with self.assertRaisesRegex(ValueError, "unknown recipient"):
            self.preview(READ)
        self.transport.pending[repo].pop()
        for status in (403, 404):
            self.transport.permission_failures[repo] = status
            with self.subTest(status=status), self.assertRaisesRegex(GHError, str(status)):
                self.preview(READ)
        self.assertEqual(self.transport.writes, [])

    def test_apply_continues_after_a_4xx_refusal(self):
        self.transport.write_responses[READ["repo"]] = (422, {})
        results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ, WRITE))
        self.assertEqual([result["outcome"] for result in results], ["failed", "invited"])
        self.assertEqual([result["role"] for result in results], ["read", "write"])
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"}), (WRITE["repo"], None)])

    def three_grants(self):
        last = {"repo": "bob/extra", "role": "write", "github_id": 103}
        add_repo(self.db, last["repo"])
        self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (last["github_id"], last["repo"]))
        self.repos[last["repo"]] = self.repos[WRITE["repo"]] | {"id": last["github_id"], "full_name": last["repo"]}
        return self.preview(READ, WRITE, last), last

    def test_connection_setup_failure_before_sending_continues_the_batch(self):
        approved, last = self.three_grants()
        real_thread = threading.Thread
        setup_threads = []

        class CapturingThread(real_thread):
            def start(thread, *args, **kwargs):
                if thread.name == "cipool-github-connect":
                    setup_threads.append(thread)
                return super(CapturingThread, thread).start(*args, **kwargs)

        def transport(method, url, headers, body):
            if method == "PUT" and urlsplit(url).path.startswith(f"/repos/{WRITE['repo']}/"):
                return github._urllib_transport(method, url, headers, body, deadline=time.monotonic() + 60)
            return self.transport(method, url, headers, body)

        self.gh.transport = transport
        with patch.object(github.threading, "Thread", CapturingThread), \
                patch.object(github.urllib.request, "getproxies", return_value={}), \
                patch.object(github._DeadlineConnection, "_addresses",
                             side_effect=socket.gaierror(socket.EAI_NONAME, "unknown host")):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        for worker in setup_threads:
            worker.join(2)
            self.assertFalse(worker.is_alive(), "connection setup worker did not settle")
        self.assertEqual([row["outcome"] for row in results], ["invited", "failed", "invited"])
        self.assertEqual(results[1]["detail"], "HTTP 0 GitHub connection failed")
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"}), (last["repo"], None)])

    def test_connection_worker_that_cannot_start_continues_the_batch(self):
        approved, last = self.three_grants()

        class Unstartable(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")

        def transport(method, url, headers, body):
            if method == "PUT" and urlsplit(url).path.startswith(f"/repos/{WRITE['repo']}/"):
                with patch.object(github.threading, "Thread", Unstartable):
                    return github._urllib_transport(method, url, headers, body, deadline=time.monotonic() + 60)
            return self.transport(method, url, headers, body)

        self.gh.transport = transport
        workers = github._setup_workers
        with patch.object(github.urllib.request, "getproxies", return_value={}), \
                patch.object(github._DeadlineConnection, "_addresses", side_effect=AssertionError("no network")):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in results], ["invited", "failed", "invited"])
        self.assertEqual(results[1]["detail"], "HTTP 0 GitHub connection setup could not start; retry")
        self.assertEqual(github._setup_workers, workers)  # the reserved slot was released
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"}), (last["repo"], None)])

    def test_unavailable_credential_for_a_write_continues_the_batch(self):
        approved, last = self.three_grants()

        class Tokens(FakeTokens):
            unavailable = False

            def token(self, owner, purpose="repo"):
                return None if self.unavailable else super().token(owner, purpose)

        self.gh.tokens = tokens = Tokens()
        invite = self.gh.invite_collaborator

        def invite_without_credential(owner, repo, *args, **kwargs):
            tokens.unavailable = repo == WRITE["repo"]
            try:
                return invite(owner, repo, *args, **kwargs)
            finally:
                tokens.unavailable = False

        with patch.object(self.gh, "invite_collaborator", side_effect=invite_without_credential):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in results], ["invited", "failed", "invited"])
        self.assertEqual(results[1]["detail"], "HTTP 0 credential unavailable")
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"}), (last["repo"], None)])

    def test_apply_stops_after_an_unconfirmed_invitation_error(self):
        for response in ((503, {}), GHError(0, "GitHub connection failed"),
                         GHError(0, "GitHub response was incomplete")):
            with self.subTest(response=response):
                self.transport.reset()
                self.transport.write_responses[READ["repo"]] = response
                results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ, WRITE))
                self.assertEqual([result["outcome"] for result in results], ["unconfirmed", "skipped"])
                self.assertEqual([result["role"] for result in results], ["read", "write"])
                self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])

    def test_apply_stops_after_an_unconfirmed_grant(self):
        for status in (204, 200):
            with self.subTest(status=status):
                self.transport.reset()
                self.transport.permission_failures.clear()
                self.transport.write_responses[READ["repo"]] = (status, None if status == 204 else {})
                self.transport.on_write = lambda: self.transport.permission_failures.update({READ["repo"]: 403})
                results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ, WRITE))
                self.assertEqual([result["outcome"] for result in results], ["unconfirmed", "skipped"])
                self.assertEqual([result["role"] for result in results], ["read", "write"])
                self.assertEqual(results[1]["detail"], "A previous grant could not be confirmed.")
                self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])

    def test_incomplete_response_after_a_confirmed_invitation_keeps_the_report(self):
        self.transport.write_responses[WRITE["repo"]] = GHError(0, "GitHub response was incomplete")
        results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ, WRITE))
        self.assertEqual(results, [
            {"repo": READ["repo"], "role": "read", "outcome": "invited", "invitation": 1},
            {"repo": WRITE["repo"], "role": "write", "outcome": "unconfirmed",
             "detail": "HTTP 0 GitHub response was incomplete"},
        ])

    def test_unreadable_201_stops_the_remaining_batch(self):
        self.transport.write_responses[READ["repo"]] = GHError(201, "GitHub returned invalid JSON")
        results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ, WRITE))
        self.assertEqual([row["outcome"] for row in results], ["unconfirmed", "skipped"])
        self.assertEqual([name for name, _ in self.transport.writes], [READ["repo"]])

    def apply_with_truncated_reply(self, raw, *grants):
        def respond(server, conn):
            server.request(conn)
            conn.sendall(raw)

        approved = self.preview(*grants)
        server = Loopback(self, respond)
        puts = []

        def transport(method, url, headers, body):
            if method != "PUT":
                return self.transport(method, url, headers, body)
            puts.append(urlsplit(url).path)
            if len(puts) > 1:
                return self.transport(method, url, headers, body)
            return github._urllib_transport(method, url, headers, body, deadline=time.monotonic() + 5)

        self.gh.transport = transport
        with patch.object(github.urllib.request, "getproxies", return_value={}):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        return results, puts, bytes(server.received)

    def test_truncated_201_stops_batch_before_second_put(self):
        results, puts, received = self.apply_with_truncated_reply(
            b"HTTP/1.1 201 X\r\nContent-Length: 100\r\n\r\n{}", READ, WRITE)
        self.assertEqual([row["outcome"] for row in results], ["unconfirmed", "skipped"])
        self.assertEqual(results[0]["detail"], "HTTP 201 GitHub response was incomplete")
        self.assertEqual(puts, [f"/repos/{READ['repo']}/collaborators/{RECIPIENT}"])
        self.assertIn(f"PUT {puts[0]}".encode(), received)

    def test_complete_invitation_body_without_chunk_trailer_is_unconfirmed(self):
        invite = {"id": 9, "repository": self.repos[READ["repo"]], "invitee": self.transport.recipient,
                  "permissions": "read"}
        raw = (b"HTTP/1.1 201 Created\r\nTransfer-Encoding: chunked\r\n\r\n" +
               f"{len(json.dumps(invite).encode()):x}\r\n".encode() + json.dumps(invite).encode() + b"\r\n0\r\n")
        results, puts, received = self.apply_with_truncated_reply(raw, READ, WRITE)
        self.assertEqual([row["outcome"] for row in results], ["unconfirmed", "skipped"])
        self.assertEqual(results[0]["detail"], "HTTP 201 GitHub response was incomplete")
        self.assertEqual(puts, [f"/repos/{READ['repo']}/collaborators/{RECIPIENT}"])
        self.assertIn(f"PUT {puts[0]}".encode(), received)

    def test_truncated_429_pauses_next_grant_for_same_credential(self):
        second = READ | {"repo": "alice/extra", "github_id": 103}
        add_repo(self.db, second["repo"])
        self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (second["github_id"], second["repo"]))
        self.repos[second["repo"]] = self.repos[READ["repo"]] | {
            "id": second["github_id"], "full_name": second["repo"],
        }
        with patch("cipool.github.time.time", return_value=1000):
            results, puts, received = self.apply_with_truncated_reply(
                b"HTTP/1.1 429 X\r\nContent-Length: 100\r\nRetry-After: 47\r\n\r\nprivate-body",
                READ, second)
        self.assertEqual(self.gh.backoff_until[self.gh.bucket("alice")], 1047)
        self.assertEqual([row["outcome"] for row in results], ["failed", "skipped"])
        self.assertTrue(all("private-body" not in row["detail"] for row in results))
        self.assertEqual(puts, [f"/repos/{READ['repo']}/collaborators/{RECIPIENT}"])
        self.assertIn(f"PUT {puts[0]}".encode(), received)

    def test_rate_limit_on_one_credential_does_not_block_independent_later_grant(self):
        second = READ | {"repo": "alice/extra", "github_id": 103}
        third = WRITE | {"repo": "carol/tools", "github_id": 104}
        self.db.x("INSERT INTO owners(login, enabled) VALUES('carol', 1)")
        for grant, owner_id, owner_type in ((second, 10, "Organization"), (third, 40, "Organization")):
            add_repo(self.db, grant["repo"])
            self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (grant["github_id"], grant["repo"]))
            self.repos[grant["repo"]] = {
                "id": grant["github_id"], "full_name": grant["repo"], "private": True, "archived": False,
                "visibility": "private", "owner": {"id": owner_id, "login": grant["repo"].split("/")[0],
                                                        "type": owner_type},
            }
        with patch("cipool.github.time.time", return_value=1000):
            results, puts, _ = self.apply_with_truncated_reply(
                b"HTTP/1.1 429 X\r\nContent-Length: 100\r\nRetry-After: 47\r\n\r\nprivate-body",
                READ, second, third)
        self.assertEqual([row["outcome"] for row in results], ["failed", "skipped", "invited"])
        self.assertEqual(puts, [f"/repos/{READ['repo']}/collaborators/{RECIPIENT}",
                                f"/repos/{third['repo']}/collaborators/{RECIPIENT}"])

    def test_204_with_verified_role_is_a_direct_grant(self):
        def grant_directly(name, permission, role_name, user_id, push):
            def write():
                if self.transport.writes[-1][0] == name:
                    self.transport.permissions[name] = {
                        "permission": permission, "role_name": role_name,
                        "user": {"id": user_id, "permissions": {"push": push}},
                    }
            return write
        for permission, role_name, user_id, push, outcome in (
                ("read", "read", 30, False, "granted"), ("write", "write", 30, True, "unconfirmed"),
                ("none", "none", None, False, "unconfirmed"), ("write", "maintain", 30, True, "unconfirmed"),
                ("read", "read", 31, False, "unconfirmed"), ("write", "read", 30, True, "unconfirmed"),
                ("read", "write", 30, False, "unconfirmed")):
            with self.subTest(permission=permission, role_name=role_name, user_id=user_id):
                self.transport.reset()
                approved = self.preview(READ, WRITE)
                self.transport.write_responses[READ["repo"]] = (204, None)
                self.transport.on_write = grant_directly(READ["repo"], permission, role_name, user_id, push)
                results = access.apply(self.gh, self.db, RECIPIENT, approved)
                self.assertEqual(results[0]["outcome"], outcome)
                self.assertNotIn("invitation", results[0])
                self.assertEqual(results[1]["outcome"], "invited" if outcome == "granted" else "skipped")
                expected_writes = [(READ["repo"], {"permission": "pull"})]
                if outcome == "granted":
                    expected_writes.append((WRITE["repo"], None))
                self.assertEqual(self.transport.writes, expected_writes)
        self.transport.reset()
        self.transport.write_responses[READ["repo"]] = (204, None)
        self.transport.on_write = lambda: self.transport.permission_failures.__setitem__(READ["repo"], 502)
        self.assertEqual(access.apply(self.gh, self.db, RECIPIENT, self.preview(READ))[0]["outcome"], "unconfirmed")

    def test_204_with_a_replaced_repository_is_unconfirmed(self):
        original = self.repos[READ["repo"]].copy()
        def grant_after_change(change):
            self.repos[READ["repo"]].update(change)
            self.transport.permissions[READ["repo"]] = {
                "permission": "read", "role_name": "read",
                "user": {"id": 30, "permissions": {"push": False}},
            }

        for change, outcome in (({}, "granted"), ({"id": 999}, "unconfirmed"),
                                ({"owner": original["owner"] | {"id": 999}}, "unconfirmed")):
            with self.subTest(change=change):
                self.transport.reset()
                self.repos[READ["repo"]] = original.copy()
                self.transport.write_responses[READ["repo"]] = (204, None)
                self.transport.on_write = lambda change=change: grant_after_change(change)
                result = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ))
                self.assertEqual(result[0]["outcome"], outcome)

    def test_204_permission_read_is_bound_to_the_approved_repository(self):
        original = self.gh.collaborator_access
        changed = False

        def replace_after_permission_read(owner, repo, recipient, **kwargs):
            nonlocal changed
            result = original(owner, repo, recipient, **kwargs)
            if changed:
                self.repos[repo]["id"] = 999
            return result

        self.transport.write_responses[READ["repo"]] = (204, None)
        def begin_replacement():
            nonlocal changed
            changed = True
            self.transport.permissions[READ["repo"]] = {
                "permission": "read", "role_name": "read", "user": {"id": 30},
            }

        self.transport.on_write = begin_replacement
        with patch.object(self.gh, "collaborator_access", side_effect=replace_after_permission_read):
            result = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ))

        self.assertEqual(result[0]["outcome"], "unconfirmed")

    def test_unconfirmed_201_stops_the_rest_of_the_batch(self):
        last = {"repo": "bob/extra", "role": "write", "github_id": 103}
        add_repo(self.db, last["repo"])
        self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (last["github_id"], last["repo"]))
        self.repos[last["repo"]] = self.repos[WRITE["repo"]] | {"id": last["github_id"], "full_name": last["repo"]}
        mismatch = {"id": 5, "repository": {"id": 999}, "invitee": {"id": 30}, "permissions": "write"}
        for response in ((201, mismatch),
                         (201, mismatch | {"repository": {"id": 102}, "invitee": {"id": 31}}),
                         (201, mismatch | {"repository": {"id": 102}, "permissions": "read"}), (201, [])):
            with self.subTest(response=response):
                self.transport.reset()
                self.transport.write_responses[WRITE["repo"]] = response
                results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ, WRITE, last))
                self.assertEqual([row["outcome"] for row in results], ["invited", "unconfirmed", "skipped"])
                self.assertEqual(results[0]["invitation"], 1)
                self.assertIn("did not match", results[2]["detail"])
                self.assertEqual([name for name, _ in self.transport.writes], [READ["repo"], WRITE["repo"]])

    def test_response_must_confirm_repo_recipient_and_role(self):
        response = {"id": 5, "repository": {"id": 101}, "invitee": {"id": 30}, "permissions": "read"}
        for change in ({"repository": {"id": 102}}, {"invitee": {"id": 31}}, {"permissions": "write"}):
            with self.subTest(change=change):
                self.transport.write_responses[READ["repo"]] = (201, response | change)
                result = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ))
                self.assertEqual(result[0]["outcome"], "unconfirmed")

    def test_stopping_or_admission_loss_before_apply_sends_nothing(self):
        approved = self.preview(READ)
        with self.assertRaises(access.ScopeChanged):
            access.apply(self.gh, self.db, RECIPIENT, approved, stopping=lambda: True)
        self.transport.on_read = lambda: self.db.x("UPDATE owners SET enabled=0 WHERE login='alice'")
        with self.assertRaises(access.ScopeChanged):
            access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [])

    def test_drain_beginning_during_the_eligibility_query_refuses_the_write(self):
        approved = self.preview(READ)
        draining = threading.Event()
        calls = []
        real_eligible = access._eligible

        def eligible(db, recipient, **kwargs):
            calls.append(recipient)
            rows = real_eligible(db, recipient, **kwargs)
            if len(calls) == 3:  # preflight preview, batch check, then the send check for the first write
                draining.set()
            return rows
        with patch("cipool.access._eligible", side_effect=eligible):
            with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                access.apply(self.gh, self.db, RECIPIENT, approved, stopping=draining.is_set)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.transport.writes, [])

    def test_send_decision_is_taken_under_the_drain_lock_and_held_while_sending(self):
        gate = threading.Lock()
        held, drains = [], []

        def write():
            held.append(gate.locked())
            # A drain that begins once the write is decided waits for it to be sent (Codex on the Opus change).
            drain = threading.Thread(target=lambda: gate.acquire() and gate.release())
            drain.start()
            drain.join(0.2)
            drains.append(drain)
            held.append(("drain finished before the send", not drain.is_alive()))
        self.transport.on_write = write
        real_eligible = access._eligible

        def eligible(db, recipient, **kwargs):
            held.append(("query", gate.locked()))
            return real_eligible(db, recipient, **kwargs)

        class Gate:
            def __enter__(self):
                gate.acquire()
                held.append("decide")
                return True

            def __exit__(self, *exc):
                gate.release()
        with patch("cipool.access._eligible", side_effect=eligible):
            results = access.apply(self.gh, self.db, RECIPIENT, self.preview(READ), gate=Gate())
        self.assertEqual(results[0]["outcome"], "invited")
        self.assertIn("decide", held)
        self.assertNotIn(("query", True), held)  # the database query runs outside the lock
        self.assertEqual(held[-2:], [True, ("drain finished before the send", False)])
        drains[0].join(5)
        self.assertFalse(gate.locked())  # released once the request is sent

    def test_contended_invitation_send_gate_refuses_put_without_drain(self):
        engine, db, *_ = make_engine()
        self.addCleanup(db.close)
        approved = self.preview(READ)
        invite = self.gh.invite_collaborator

        def invite_while_contended(*args, **kwargs):
            with engine._invitation_send_lock:
                self.assertFalse(engine.draining.is_set())
                return invite(*args, **kwargs)

        with patch.object(self.gh, "invite_collaborator", side_effect=invite_while_contended) as attempted:
            with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                access.apply(self.gh, self.db, RECIPIENT, approved, stopping=engine.draining.is_set,
                             gate=engine.invitation_send_gate)
        attempted.assert_called_once()
        self.assertEqual(self.transport.writes, [])

    def test_stopping_between_grants_skips_their_reads(self):
        approved = self.preview(READ, WRITE)
        reads_after_write = []
        self.transport.on_read = lambda: reads_after_write.append(1) if self.transport.writes else None
        results = access.apply(self.gh, self.db, RECIPIENT, approved, stopping=lambda: bool(self.transport.writes))
        self.assertEqual([row["outcome"] for row in results], ["invited", "skipped"])
        self.assertEqual(results[1]["detail"], "The controller is stopping.")
        self.assertEqual(reads_after_write, [])

    def test_write_refused_at_the_deadline_is_skipped_not_failed(self):
        approved = self.preview(READ, WRITE)
        calls = []

        def invite(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 2:
                raise WriteRefused()
            return 201, {"id": 1, "repository": {"id": 101}, "invitee": {"id": 30}, "permissions": "read"}
        with patch.object(self.gh, "invite_collaborator", side_effect=invite):
            results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in results], ["invited", "skipped"])

    def test_local_change_after_first_invitation_skips_remaining_writes(self):
        send = self.gh.invite_collaborator

        def disable_after_send(owner, repo, *args, **kwargs):
            response = send(owner, repo, *args, **kwargs)
            if repo == READ["repo"]:
                self.db.x("UPDATE repos SET enabled=0 WHERE full_name=?", (WRITE["repo"],))
            return response

        approved = self.preview(READ, WRITE)
        with patch.object(self.gh, "invite_collaborator", side_effect=disable_after_send):
            result = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in result], ["invited", "skipped"])
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])

    def test_remote_drift_after_first_write_skips_remainder(self):
        last = {"repo": "bob/extra", "role": "write", "github_id": 103}
        add_repo(self.db, last["repo"])
        self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (last["github_id"], last["repo"]))
        self.repos[last["repo"]] = self.repos[WRITE["repo"]] | {"id": last["github_id"], "full_name": last["repo"]}
        approved = self.preview(READ, WRITE, last)

        def change_second_repo():
            if self.transport.writes:
                self.repos[WRITE["repo"]]["archived"] = True

        self.transport.on_read = change_second_repo
        results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([result["outcome"] for result in results], ["invited", "skipped", "skipped"])
        self.assertIn("scope", results[1]["detail"])
        self.assertEqual(self.transport.writes, [(READ["repo"], {"permission": "pull"})])

    def test_identity_drift_after_preflight_before_first_write_aborts(self):
        approved = self.preview(READ, WRITE)
        with patch("cipool.access._identity", side_effect=[(10, "Organization", 30), (20, "User", 30),
                                                         (11, "Organization", 30)]):
            with self.assertRaisesRegex(access.ScopeChanged, "No invitations sent"):
                access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [])

    def test_unconfirmed_identity_cannot_preview(self):
        # Python treats True as equal to 1. GitHub identities must be actual integers.
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name=?", (READ["repo"],))
        self.repos[READ["repo"]]["id"] = True
        with self.assertRaisesRegex(ValueError, "recorded repository identity"):
            self.preview(READ | {"github_id": 1})

    def test_apply_refuses_concurrent_batch(self):
        approved = self.preview(READ)
        with self.db.operation("collaborator-invitations"), self.assertRaisesRegex(access.ScopeChanged, "in progress"):
            access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual(self.transport.writes, [])

    def test_apply_error_propagates_and_releases_operation_lock(self):
        approved = self.preview(READ)

        def fail_after_acquiring(*args):
            with self.db.operation("collaborator-invitations", blocking=False) as acquired:
                self.assertFalse(acquired)
            raise OSError("apply failed")

        with patch.object(access, "_apply", side_effect=fail_after_acquiring):
            with self.assertRaisesRegex(OSError, "apply failed"):
                access.apply(self.gh, self.db, RECIPIENT, approved)
        results = access.apply(self.gh, self.db, RECIPIENT, approved)
        self.assertEqual([row["outcome"] for row in results], ["invited"])

    def test_preview_store_expires_and_consumes_tokens(self):
        pending = access.PendingPreviews()
        approved = self.preview(READ)
        with patch("cipool.access.time.monotonic", return_value=0):
            used = pending.store(approved)
            expired = pending.store(approved)
            self.assertEqual(pending.take(used), approved)
        with patch("cipool.access.time.monotonic", return_value=access.PREVIEW_TTL):
            for key in (used, expired, "unknown"):
                with self.assertRaises(access.ScopeChanged):
                    pending.take(key)
        with patch("cipool.access.MAX_PREVIEWS", 1), patch("cipool.access.time.monotonic", return_value=0):
            first = pending.store(approved)
            with self.assertRaisesRegex(access.ScopeChanged, "Too many"):
                pending.store(approved)
        with patch("cipool.access.MAX_PREVIEWS", 1), patch("cipool.access.time.monotonic", return_value=access.PREVIEW_TTL):
            pending.store(approved)
            with self.assertRaises(access.ScopeChanged):
                pending.take(first)
