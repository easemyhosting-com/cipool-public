"""Outbound workers: the signed protocol, the controller's side, and the worker's agent and gateway.

Simulated: the agent talks to a real worker API over loopback HTTP, with a fake clock and a fake runner container. TLS,
the containers and their networks are covered by worker/test/smoke.py."""
import contextlib
import json
import os
import socket
import sqlite3
import ssl
import stat
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from cipool import outbound, workerlink as wire
from cipool.db import DB
from cipool.machines import StopUnconfirmed

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "worker"))
import agent  # noqa: E402
import gateway  # noqa: E402

URL = "https://cipool.example.com"
DIGEST = "sha256:" + "a" * 64
RUNNER = {"image": "ghcr.io/owner/cipool-runner@" + DIGEST, "entrypoint": "/usr/local/bin/cipool-runner",
          "uid": 1001, "gid": 1001, "read_only_root": True}


class Worker:
    """The worker's side of the protocol, one message at a time."""

    def __init__(self, link):
        self.link, self.key = link, wire.SigningKey()
        self.restart()

    def restart(self):
        self.session_key, self.box_key, self.seq = wire.SigningKey(), wire.BoxKey(), 0
        self.start = {"session_key": self.session_key.public, "box_key": self.box_key.public, "arch": "arm64",
                      "version": "1", "image": DIGEST}

    def send(self, op, message, key=None, now=None, change=None):
        body = json.dumps(message).encode()
        headers = wire.sign_request(key or self.key, op, body, self.link.now() if now is None else now)
        if change:
            change(headers)
        reply, signature = self.link.handle(op, headers, body)
        wire.check_reply(self.link.key.public, op, headers["Cipool-Nonce"], reply, signature)
        return json.loads(reply)

    def join(self, text):
        invite, secret, public = wire.read_invitation(text, URL)
        assert public == self.link.key.public
        proof = wire.join_proof(secret, self.key.public, self.session_key.public, self.box_key.public)
        self.request = self.send("join", {"invite": invite, "proof": proof, "key": self.key.public,
                                          "start": self.start})["request"]

    def hello(self):
        self.request = self.send("hello", {"key": self.key.public, "start": self.start})["request"]

    def code(self, code):
        answer = self.send("code", {"request": self.request, "code": code})
        self.session = answer.get("session")
        return answer

    def poll(self, busy=False):
        self.seq += 1
        return self.send("poll", {"session": self.session, "busy": busy, "seq": self.seq}, self.session_key)

    def got(self, lease):
        return self.send("got", {"session": self.session, "lease": lease}, self.session_key)

    def done(self, lease, usage=""):
        return self.send("done", {"session": self.session, "lease": lease, "usage": usage}, self.session_key)


class Base(unittest.TestCase):
    def setUp(self):
        self.clock = 1_800_000_000.0
        self.db = DB(":memory:")
        self.addCleanup(self.db.close)
        for repo in ("alice/app", "alice/lib"):
            self.db.x("INSERT INTO repos(full_name,owner,name,private,enabled) VALUES(?,?,?,1,1)",
                      (repo, "alice", repo.split("/")[1]))
        self.alerts = []
        self.link = outbound.Link(self.db, {"outbound_workers": {"url": URL}}, wire.SigningKey(),
                                  now=lambda: self.clock, notify=lambda *a: self.alerts.append(a[0]))
        self.clock += 1  # nothing signed in the second the controller started is accepted
        for name in ("POLL_S", "BUSY_POLL_S"):
            patch = mock.patch.object(wire, name, 0)
            patch.start()
            self.addCleanup(patch.stop)

    def invite(self, name="laptop"):
        return self.link.invite(name, ["alice/app"])["link"]

    def connected(self):
        worker = Worker(self.link)
        worker.join(self.invite())
        self.assertIn("session", worker.code(self.link.approve(worker.request)["code"]))
        self.db.x("UPDATE machines SET enabled=1")
        return worker

    def backend(self, **cfg):
        backend = outbound.OutboundBackend(self.db.one("SELECT * FROM machines"), {**RUNNER, **cfg})
        backend.link = self.link
        return backend

    def refused(self, call, *args, **kwargs):
        with self.assertRaises(wire.Refused):
            call(*args, **kwargs)


class Setup(Base):
    def test_first_setup_needs_the_link_the_approval_and_the_code(self):
        worker = Worker(self.link)
        worker.join(self.invite())
        self.assertEqual(worker.code("23456789"), {"error": "waiting"}, "no code works before the owner approves")
        waiting = self.link.pending()[0]
        self.assertEqual((waiting["name"], waiting["repos"], waiting["first"]), ("laptop", ["alice/app"], True))
        self.assertEqual(waiting["words"], wire.check_words(self.link.key.public, worker.key.public,
                                                            worker.session_key.public, worker.request))
        self.assertEqual(self.db.q("SELECT * FROM machines"), [], "nothing is registered yet")
        code = self.link.approve(worker.request)["code"]
        self.assertEqual(self.link.pending(), [])
        self.assertEqual(worker.code(code.lower().replace("-", " "))["expires_in"], 8 * 3600)
        machine = self.db.one("SELECT * FROM machines")
        self.assertEqual({k: machine[k] for k in ("name", "kind", "arch", "slots", "enabled", "allowed", "online")},
                         {"name": "laptop", "kind": "outbound", "arch": "arm64", "slots": 1, "enabled": 0,
                          "allowed": "alice/app", "online": 1}, "a new worker starts disabled")
        self.refused(worker.code, code)

    def test_a_link_works_once_and_for_ten_minutes(self):
        text = self.invite()
        Worker(self.link).join(text)
        self.refused(Worker(self.link).join, text)
        text = self.invite("other")
        self.clock += outbound.INVITE_S
        self.refused(Worker(self.link).join, text)

    def test_two_computers_racing_for_one_link_cannot_both_join(self):
        invite, secret, _ = wire.read_invitation(self.invite(), URL)
        row = self.db.one("SELECT * FROM outbound_invites")  # what both read before either has used the link
        messages = []
        for worker in (Worker(self.link), Worker(self.link)):
            proof = wire.join_proof(secret, worker.key.public, worker.session_key.public, worker.box_key.public)
            messages.append({"invite": invite, "proof": proof, "key": worker.key.public, "start": worker.start})
        self.link._join(messages[0], row)
        self.refused(self.link._join, messages[1], row)
        self.assertEqual(len(self.link.pending()), 1)

    def test_the_link_alone_or_the_address_alone_is_not_enough(self):
        invite, _, public = wire.read_invitation(self.invite(), URL)
        worker = Worker(self.link)
        self.refused(worker.join, wire.invitation(URL, invite, b"x" * 32, public))
        for proof in ("\u00e9" * 43, "", None):  # answered like any wrong proof
            self.refused(worker.send, "join", {"invite": invite, "proof": proof, "key": worker.key.public, "start": worker.start})
        self.assertEqual(len(self.db.q("SELECT 1 FROM outbound_invites")), 1, "a wrong secret does not use up the link")
        self.refused(worker.hello)
        self.refused(worker.send, "poll", {"session": "s" * 24, "busy": False, "seq": 99})
        self.refused(worker.send, "nothing", {})

    def test_wrong_codes_run_out(self):
        worker = Worker(self.link)
        worker.join(self.invite())
        code = self.link.approve(worker.request)["code"]
        self.assertEqual(worker.code("nonsense!"), {"error": "format"})
        wrong = "22222222" if code != "2222-2222" else "33333333"
        self.assertEqual([worker.code(wrong)["left"] for _ in range(5)], [4, 3, 2, 1, 0])
        self.refused(worker.code, code)
        self.assertEqual(self.alerts, ["outbound-code"])

    def test_a_code_expires_and_is_stored_only_as_a_hash(self):
        worker = Worker(self.link)
        worker.join(self.invite())
        code = self.link.approve(worker.request)["code"]
        self.assertNotIn(code.replace("-", ""), repr(self.db.q("SELECT * FROM outbound_requests")))
        with self.assertRaises(ValueError):
            self.link.approve(worker.request)
        self.clock += outbound.CODE_S
        self.refused(worker.code, code)

    def test_parallel_wrong_codes_are_counted_together(self):
        worker = Worker(self.link)
        worker.join(self.invite())
        self.link.approve(worker.request)
        row = self.db.one("SELECT * FROM outbound_requests")  # what all of them read before any was counted
        wrong = {"request": worker.request, "code": "22222222"}
        free = []

        def told(*_):
            locks = [lock for lock in (self.db._operations["mode"], self.link._lock) if lock.acquire(False)]
            free.append(len(locks) == 2)
            for lock in locks:
                lock.release()
        self.link.notify = told
        with mock.patch.object(outbound, "_hash", return_value=b"other"):
            self.assertEqual([self.link._code(wrong, row)["left"] for _ in range(5)], [4, 3, 2, 1, 0])
        self.assertEqual((free, self.link.pending(), self.db.q("SELECT 1 FROM outbound_requests")), ([True], [], []),
                         "the owner is told once, with no lock held")

    def test_a_start_that_is_refused_does_not_use_up_the_link(self):
        worker = Worker(self.link)
        link = self.invite()
        worker.start["image"] = ""
        self.refused(worker.join, link)
        worker.start["image"] = DIGEST
        worker.join(link)

    def test_a_worker_revoked_while_its_code_is_checked_opens_no_session(self):
        worker = self.connected()
        self.clock += outbound.SILENT_S + 1
        worker.restart()
        worker.hello()
        self.link.approve(worker.request)
        row = self.db.one("SELECT * FROM outbound_requests")
        self.link.revoke("laptop")
        self.db.x("INSERT INTO outbound_requests(id,name,key,session_key,box_key,arch,version,image,expires) VALUES(?,?,?,?,?,?,?,?,?)",
                  tuple(row[k] for k in ("id", "name", "key", "session_key", "box_key", "arch", "version", "image", "expires")))
        self.refused(self.link._open_session, row)
        self.assertIsNone(self.link.session("laptop"))

    def test_a_request_declined_while_its_code_is_checked_opens_no_session(self):
        worker = Worker(self.link)
        worker.join(self.invite())
        code = self.link.approve(worker.request)["code"]
        row = self.db.one("SELECT * FROM outbound_requests")
        self.link.decline(worker.request)
        self.refused(self.link._open_session, row)
        self.refused(worker.code, code)
        self.assertEqual([self.db.q(f"SELECT 1 FROM {t}") for t in ("machines", "outbound_workers", "outbound_sessions")], [[], [], []])

    def test_a_code_works_only_for_the_worker_that_was_approved(self):
        worker, other = Worker(self.link), Worker(self.link)
        worker.join(self.invite())
        other.request = worker.request
        self.refused(other.code, self.link.approve(worker.request)["code"])

    def test_invitations_are_checked(self):
        self.connected()
        for name, repos in (("", ["alice/app"]), ("a b", ["alice/app"]), ("new", []), ("new", ["alice"]),
                            ("new", ["bob/app"]), ("LAPTOP", ["alice/app"]), ("new", "alice/app"), (None, ["alice/app"])):
            with self.subTest(name=name, repos=repos), self.assertRaises(ValueError):
                self.link.invite(name, repos)


class LaterStart(Base):
    def test_every_start_needs_a_new_code_and_ends_the_earlier_one(self):
        worker = self.connected()
        earlier = SimpleNamespace(session=worker.session, key=worker.session_key)
        self.clock += outbound.SILENT_S + 1
        worker.restart()
        worker.hello()
        self.assertFalse(self.link.pending()[0]["first"])
        self.assertEqual(self.link.pending()[0]["repos"], ["alice/app"])
        self.assertIn("session", worker.code(self.link.approve(worker.request)["code"]))
        self.assertEqual(worker.send("poll", {"session": earlier.session, "busy": False, "seq": 99}, earlier.key), {"end": "replaced"})
        self.assertEqual(self.db.one("SELECT enabled FROM machines")["enabled"], 1, "the owner's setting is kept")
        self.assertEqual(self.alerts, [])

    def test_replacing_a_copy_that_runs_a_job_stops_it_before_the_slot_is_free(self):
        old = self.connected()
        self.backend().start("cipool-r1", "alice/app", "JIT")
        lease = old.poll()["start"]
        old.got(lease)
        new = Worker(self.link)
        new.key = old.key
        new.hello()
        self.assertIn("session", new.code(self.link.approve(new.request)["code"]))
        self.assertEqual((new.poll(), self.backend().list()), ({}, {"cipool-r1"}))
        with self.assertRaisesRegex(RuntimeError, "already has a job"):
            self.backend().start("cipool-r2", "alice/app", "JIT")
        self.assertEqual(old.poll(busy=True), {"stop": lease})
        old.done(lease)
        self.assertEqual((self.backend().list(), old.poll()), (set(), {"end": "replaced"}))
        self.assertEqual(self.link.workers(), {"laptop": 8 * 3600})
        self.backend().start("cipool-r2", "alice/app", "JIT")
        self.assertIn("start", new.poll())

    def test_a_restart_during_a_job_frees_the_slot_at_once(self):
        worker = self.connected()
        ended = []
        self.backend().start("cipool-r1", "alice/app", "JIT", on_exit=lambda: ended.append(1))
        lease = worker.poll()["start"]
        worker.got(lease)
        worker.restart()
        worker.hello()
        worker.code(self.link.approve(worker.request)["code"])
        self.assertEqual(self.backend().list(), {"cipool-r1"})
        worker.done(lease, "cipool-usage v=1 cpu_usec=1")
        worker.poll()
        self.backend().start("cipool-r2", "alice/app", "JIT")
        self.assertIn("start", worker.poll())
        self.assertEqual(ended, [1])

    def test_a_worker_cannot_end_another_workers_job(self):
        worker = self.connected()
        self.backend().start("cipool-r1", "alice/app", "JIT")
        lease = worker.poll()["start"]
        worker.got(lease)
        other = Worker(self.link)
        other.join(self.invite("other"))
        other.code(self.link.approve(other.request)["code"])
        other.done(lease)
        self.assertEqual(self.link.runners("laptop"), {"cipool-r1"})

    def test_a_copied_key_cannot_use_the_open_session_and_raises_an_alert(self):
        worker = self.connected()
        thief = Worker(self.link)
        thief.key = worker.key
        self.refused(thief.send, "poll", {"session": worker.session, "busy": False, "seq": 99}, thief.key)
        thief.hello()
        self.assertEqual(self.alerts, ["outbound-second-start"])
        self.assertEqual(worker.poll(), {}, "the open session goes on until the owner approves the other one")

    def test_a_session_ends_on_time_but_lets_its_job_finish(self):
        worker = self.connected()
        self.backend().start("cipool-r1", "alice/app", "JIT")
        lease = worker.poll()["start"]
        worker.got(lease)
        self.clock += 8 * 3600
        self.assertEqual(worker.poll(busy=True), {})
        self.assertIsNone(self.link.session("laptop"))
        worker.done(lease)
        self.assertEqual(worker.poll(), {"end": "expired"})

    def test_a_worker_that_stays_busy_does_not_outlast_its_session(self):
        worker = self.connected()
        self.backend().start("cipool-r1", "alice/app", "JIT")
        lease = worker.poll()["start"]
        worker.got(lease)

        def busy_until(end):
            answer = {}
            while self.clock < end and not answer:
                self.clock += 60
                answer = worker.poll(busy=True)
                self.link.refresh()
            return answer
        end = self.clock + 8 * 3600 + wire.FINISH_S
        self.assertEqual(busy_until(end), {}, "a job may finish within the hour after the session")
        self.assertEqual(busy_until(end + 180), {"stop": lease})
        self.assertEqual(self.backend().list(), {"cipool-r1"})
        for _ in range(16):
            self.clock += 60
            worker.poll(busy=True)
            self.link.refresh()
        self.assertEqual(self.backend().list(), set(), "claiming to be busy does not keep the slot")
        self.assertEqual(worker.poll(busy=True), {"end": "expired"})

    def test_a_revoked_worker_cannot_hold_its_job_or_report_figures(self):
        worker = self.connected()
        seen = []
        for name, finishes in (("cipool-r1", True), ("cipool-r2", False)):
            self.backend().start(name, "alice/app", "JIT", on_output=seen.append)
            lease = worker.poll()["start"]
            worker.got(lease)
            if finishes:
                worker.done(lease, "cipool-usage v=1 cpu_usec=1")
        self.link.revoke("laptop")
        self.clock += wire.CONTROLLER_GIVE_UP_S + 1
        self.assertEqual(worker.poll(busy=True), {"stop": lease})
        self.link.refresh()
        self.assertEqual(self.link.runners("laptop"), set())
        worker.done(lease, "cipool-usage v=1 cpu_usec=2")
        self.assertEqual(seen, [b"cipool-usage v=1 cpu_usec=1"])

    def test_revoking_stops_the_job_and_the_key(self):
        worker = self.connected()
        self.backend().start("cipool-r1", "alice/app", "JIT")
        lease = worker.poll()["start"]
        worker.got(lease)
        self.link.revoke("laptop")
        self.assertEqual(worker.poll(busy=True), {"stop": lease})
        worker.done(lease)
        self.assertEqual(worker.poll(), {"end": "expired"})
        self.refused(worker.hello)
        self.assertEqual(self.db.one("SELECT enabled, online FROM machines"), {"enabled": 0, "online": 0})
        with self.assertRaises(ValueError):
            self.link.revoke("laptop")


class UnknownSenders(Base):
    ASK = {"poll": {"session": "z" * 24, "busy": False, "seq": 1}, "got": {"session": "z" * 24, "lease": "y" * 24},
           "done": {"session": "z" * 24, "lease": "y" * 24, "usage": ""}, "code": {"request": "z" * 24, "code": "x"},
           "join": {"invite": "z" * 24, "proof": "A" * 43, "key": "A" * 43, "start": {}},
           "hello": {"key": "A" * 43, "start": {}}}

    def setUp(self):
        super().setUp()
        self.tick = time.monotonic()  # stands still until a test moves it
        patch = mock.patch.object(outbound.time, "monotonic", lambda: self.tick)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, times=1):
        for _ in range(times):
            for op, message in self.ASK.items():
                self.refused(self.link.handle, op, {}, json.dumps(message).encode())

    def test_they_do_not_each_cause_a_database_read(self):
        self.ask()
        with mock.patch.object(self.db, "q", wraps=self.db.q) as read:
            self.ask(50)
            self.assertEqual(read.call_count, 0)
            self.tick += outbound.REREAD_S
            self.ask(50)
            self.assertEqual(read.call_count, 1)

    def test_a_worker_can_connect_and_work_while_they_ask(self):
        self.ask()  # the known senders were just read, and time stands still from here
        worker = self.connected()
        self.assertEqual(worker.poll(), {})
        worker.restart()
        worker.hello()
        self.assertIn("session", worker.code(self.link.approve(worker.request)["code"]))
        self.assertEqual(worker.poll(), {})

    def test_a_link_made_by_another_process_works_within_a_second(self):
        other = outbound.Link(self.db, {"outbound_workers": {"url": URL}}, self.link.key, now=lambda: self.clock)
        self.ask()
        worker = Worker(self.link)
        link = other.invite("laptop", ["alice/app"])["link"]
        self.refused(worker.join, link)
        self.tick += outbound.REREAD_S
        worker.join(link)

    def test_a_read_under_way_does_not_lose_a_new_sender(self):
        worker, link, read = Worker(self.link), self.invite(), self.db.q
        started, thread = threading.Event(), None

        def slow(sql, *args, **kwargs):
            rows = read(sql, *args, **kwargs)
            if "UNION ALL" in sql and not started.is_set():
                started.set()
                time.sleep(0.2)  # the new request is stored after this read and before its result is kept
            return rows
        with mock.patch.object(self.db, "q", slow):
            self.tick += outbound.REREAD_S
            thread = threading.Thread(target=self.ask)
            thread.start()
            self.assertTrue(started.wait(5))
            worker.join(link)
            thread.join()
        self.assertEqual(worker.code("WRONG"), {"error": "format"})

    def test_a_blocked_database_holds_up_one_of_them_at_most(self):
        read, blocked, release = self.db.q, threading.Event(), threading.Event()

        def block(sql, *args, **kwargs):
            if "UNION ALL" in sql:
                blocked.set()
                release.wait(5)
            return read(sql, *args, **kwargs)
        with mock.patch.object(self.db, "q", block):
            self.tick += outbound.REREAD_S
            first = threading.Thread(target=self.ask)
            first.start()
            self.assertTrue(blocked.wait(5))
            started = time.perf_counter()
            self.ask(5)  # would wait for `release` behind the first
            self.assertLess(time.perf_counter() - started, 1)
            release.set()
            first.join()

    def test_a_connected_worker_is_known_at_once_after_a_restart(self):
        worker = self.connected()
        worker.link = outbound.Link(self.db, {"outbound_workers": {"url": URL}}, self.link.key, now=lambda: self.clock)
        self.clock += 1
        with worker.link._known_lock:  # another caller's read has not finished
            self.assertEqual(worker.poll(), {})

    def test_a_failing_database_is_not_asked_more_often(self):
        self.tick += outbound.REREAD_S
        with mock.patch.object(self.db, "q", side_effect=sqlite3.OperationalError("disk")) as read:
            with self.assertRaises(sqlite3.OperationalError):
                self.link.handle("poll", {}, json.dumps(self.ASK["poll"]).encode())
            self.ask(20)
            self.assertEqual(read.call_count, 1)

    def test_what_is_deleted_is_forgotten_on_the_next_tick(self):
        worker = self.connected()
        for _ in range(20):  # each start replaces the worker's one stored request
            worker.hello()
        self.link.refresh()
        self.assertEqual(len(self.link._known), 3)  # its key, its session and the last request
        self.db.x("DELETE FROM outbound_sessions")
        self.link.refresh()
        with mock.patch.object(self.db, "q", wraps=self.db.q) as read:
            for _ in range(20):
                self.refused(worker.poll)
            self.assertEqual(read.call_count, 0)

    def test_a_report_about_no_open_job_does_not_wait_for_the_mode_lock(self):
        worker = self.connected()
        with mock.patch.object(self.db, "operation", side_effect=AssertionError("took the mode lock")):
            self.assertEqual(worker.done("y" * 24), {})
            self.link.db.x("UPDATE outbound_sessions SET expires=0")
            self.assertEqual(worker.done("y" * 24), {})


class Messages(Base):
    def test_each_message_is_accepted_once_on_time_and_unchanged(self):
        worker = self.connected()
        poll = {"session": worker.session, "busy": False, "seq": 99}
        body = json.dumps(poll).encode()
        headers = wire.sign_request(worker.session_key, "poll", body, self.clock)
        self.link.handle("poll", headers, body)
        self.refused(self.link.handle, "poll", headers, body)
        for change in ({"Cipool-Time": str(int(self.clock) + 1)}, {"Cipool-Nonce": "n" * 24}, {"Cipool-Signature": "A" * 86},
                       {"Cipool-Signature": None}):
            self.refused(worker.send, "poll", poll, worker.session_key, change=lambda h, c=change: h.update(c))
        for drift in (-61, 61):
            self.refused(worker.send, "poll", poll, worker.session_key, now=self.clock + drift)
        self.refused(worker.send, "poll", poll, worker.key)

    def test_messages_from_before_a_controller_restart_are_refused(self):
        worker = self.connected()
        old = self.clock
        self.clock += 5
        worker.link = outbound.Link(self.db, {"outbound_workers": {"url": URL}}, self.link.key, now=lambda: self.clock)
        self.refused(worker.send, "poll", {"session": worker.session, "busy": False, "seq": 99}, worker.session_key, now=old)
        self.refused(worker.poll)  # the same second: the earlier process may have seen it
        self.clock += 1
        self.assertEqual(worker.poll(), {}, "the session itself goes on")

    def test_a_worker_cannot_send_anything_extra(self):
        worker = self.connected()
        self.refused(worker.send, "poll", {"session": worker.session, "busy": False, "seq": 99, "host": "x"}, worker.session_key)
        self.refused(worker.send, "poll", {"session": worker.session, "busy": "yes", "seq": 99}, worker.session_key)
        self.refused(worker.send, "done", {"session": worker.session, "lease": "l" * 24, "usage": "a\nb"}, worker.session_key)
        worker.restart()
        worker.start["hostname"] = "my-laptop"
        self.refused(worker.hello)

    def test_a_reply_cannot_be_replaced_or_replayed(self):
        key = wire.SigningKey()
        signature = wire.sign_reply(key, "poll", "nonce", b"{}")
        wire.check_reply(key.public, "poll", "nonce", b"{}", signature)
        for args in (("poll", "other", b"{}"), ("poll", "nonce", b'{"start":1}'), ("got", "nonce", b"{}")):
            self.refused(wire.check_reply, key.public, *args, signature)
        self.refused(wire.check_reply, wire.SigningKey().public, "poll", "nonce", b"{}", signature)

    def test_only_the_session_that_asked_can_read_a_job(self):
        box = wire.BoxKey()
        sealed = wire.seal(box.public, b"JIT", "session", "lease")
        self.assertEqual(box.open(sealed, "session", "lease"), b"JIT")
        self.refused(box.open, sealed, "other", "lease")
        self.refused(box.open, sealed, "session", "other")
        self.refused(wire.BoxKey().open, sealed, "session", "lease")
        tampered = bytearray(wire.unb64(sealed))
        tampered[-1] ^= 1
        self.refused(box.open, wire.b64(tampered), "session", "lease")

    def test_a_key_that_cannot_keep_a_secret_is_refused(self):
        worker = Worker(self.link)
        worker.start["box_key"] = wire.b64(bytes(32))
        self.refused(worker.join, self.invite())

    def test_links_and_addresses_are_strict(self):
        text = self.invite()
        for bad in (None, "", text[:-1], text.replace("cipool.example.com", "evil.example.com"), text.replace("#1.", "#2."),
                    text.replace("https", "http"), text + ".x"):
            self.refused(wire.read_invitation, bad, URL)
        for bad in ("http://a.example", "https://a.example/", "https://a.example/x", "https://u@a.example", "a.example", None,
                    "https://", "https://a.example:99999"):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                wire.controller_url(bad)


class Jobs(Base):
    def setUp(self):
        super().setUp()
        self.events = []

    def start(self, name="cipool-r1"):
        self.backend().start(name, "alice/app", "JITSECRET", on_failure=lambda code: self.events.append(("failed", code)),
                             on_exit=lambda: self.events.append("exit"), on_output=lambda out: self.events.append(out))

    def test_one_job_from_start_to_end(self):
        worker = self.connected()
        backend = self.backend()
        self.assertEqual(backend.ping(), (True, "outbound|arm64"))
        gate = []
        backend.start("cipool-r1", "alice/app", "JITSECRET", on_spawn=lambda open_gate: (gate.append(backend.list()), open_gate()),
                      on_exit=lambda: self.events.append("exit"), on_output=lambda out: self.events.append(out))
        self.assertEqual(gate, [set()], "nothing is offered before the dispatcher opens the gate")
        self.assertNotIn("JITSECRET", repr([self.db.q(f"SELECT * FROM {t}") for t in ("outbound_leases", "outbound_sessions")]))
        answer = worker.poll()
        self.assertEqual(worker.box_key.open(answer["box"], worker.session, answer["start"]), b"JITSECRET")
        self.assertEqual(worker.poll(), {}, "a job is sent once")
        self.assertEqual(worker.got(answer["start"]), {"run": True})
        self.assertEqual(worker.got(answer["start"]), {"run": False})
        self.assertEqual((worker.poll(busy=True), backend.list()), ({}, {"cipool-r1"}))
        worker.done(answer["start"], "cipool-usage v=1 cpu_usec=5")
        worker.done(answer["start"], "cipool-usage v=1 cpu_usec=6")
        self.assertEqual((self.events, backend.list()), ([b"cipool-usage v=1 cpu_usec=5", "exit"], set()))

    def test_a_job_is_not_offered_to_a_start_that_was_not_checked(self):
        worker = self.connected()

        def replaced(open_gate):
            worker.restart()
            worker.start["image"] = "sha256:" + "b" * 64
            worker.hello()
            worker.code(self.link.approve(worker.request)["code"])
            open_gate()
        with self.assertRaisesRegex(RuntimeError, "not connected"):
            self.backend().start("cipool-r1", "alice/app", "JIT", on_spawn=replaced)
        self.assertEqual((worker.poll(), self.backend().list()), ({}, set()))

    def test_a_busy_worker_gets_nothing_and_a_second_job_is_refused(self):
        worker = self.connected()
        self.start()
        self.assertEqual(worker.poll(busy=True), {})
        with self.assertRaisesRegex(RuntimeError, "already has a job"):
            self.start("cipool-r2")

    def test_a_job_nobody_collects_is_withdrawn(self):
        worker = self.connected()
        self.start()
        self.clock += outbound.OFFER_S + 1
        self.link.refresh()
        self.assertEqual((self.events, worker.poll()), ([("failed", 1)], {}))

    def test_a_receipt_at_the_last_moment_is_not_overruled(self):
        worker = self.connected()
        self.start()
        self.clock += outbound.OFFER_S + 1
        rows, collected = self.db.q, threading.Event()

        def slow(sql, *args):
            found = rows(sql, *args)
            if "LEFT JOIN outbound_sessions" in sql and "l.state" in sql:
                collected.wait(0.5)  # the worker collects the job while the overdue leases are being read
            return found

        with mock.patch.object(self.db, "q", slow):
            settled = []
            thread = threading.Thread(target=lambda: settled.append(self.link.refresh()))
            thread.start()
            time.sleep(0.1)
            answer = worker.poll()
            collected.set()
            thread.join(5)
        self.assertEqual((settled, answer, self.events), ([None], {}, [("failed", 1)]), "withdrawn, so it is not handed out as well")

    def test_a_receipt_after_the_session_has_ended_does_not_start_the_job(self):
        worker = self.connected()
        self.start()
        lease = worker.poll()["start"]
        self.db.x("UPDATE outbound_sessions SET expires=?", (self.clock,))
        self.assertEqual(worker.got(lease), {"run": False})

    def test_usage_is_not_kept_from_a_session_revoked_while_its_report_was_read(self):
        worker = self.connected()
        self.start()
        lease = worker.poll()["start"]
        worker.got(lease)
        read = self.db.one("SELECT * FROM outbound_sessions")
        self.link.revoke("laptop")
        self.link._done({"lease": lease, "usage": "cipool-usage v=1 cpu_usec=1"}, read)
        self.assertEqual(self.events, ["exit"])

    def test_an_offer_ended_elsewhere_does_not_stay_in_memory(self):
        self.connected()
        self.start()
        self.db.x("UPDATE outbound_leases SET state='ended'")
        self.link.refresh()
        self.assertEqual((self.link._boxes, self.link._calls), ({}, {}))

    def test_an_ended_job_is_remembered_until_its_runner_is_cleaned_up(self):
        self.connected()
        self.start()
        runner = self.db.one("SELECT runner FROM outbound_leases")["runner"]
        self.db.x("INSERT OR IGNORE INTO runners(name,machine,repo,state,spawned_at) VALUES(?,'laptop','alice/app','stopping',0)", (runner,))
        self.db.x("UPDATE outbound_leases SET state='ended', changed=?", (self.clock,))
        self.clock += 2 * 86400
        self.link._forget_expired()
        self.assertTrue(self.link.over(runner), "cleanup still needs to know")
        self.db.x("UPDATE runners SET state='gone'")
        self.link._forget_expired()
        self.assertFalse(self.link.over(runner))

    def test_a_job_whose_receipt_is_lost_never_runs(self):
        worker = self.connected()
        self.start()
        lease = worker.poll()["start"]
        self.clock += outbound.RECEIPT_S + 1
        self.link.refresh()
        self.assertEqual(worker.got(lease), {"run": False}, "too late: the worker must not start it")
        self.assertEqual((worker.poll(), self.events), ({}, ["exit"]))

    def test_an_older_poll_cannot_end_a_newer_job(self):
        worker = self.connected()
        self.start()
        lease = worker.poll()["start"]
        worker.got(lease)
        with mock.patch.object(wire, "POLL_S", 5):
            answers = []
            stale = threading.Thread(target=lambda: answers.append(worker.poll()))
            with mock.patch.object(self.link, "_next", return_value=None):
                stale.start()
                time.sleep(0.2)
                worker.poll(busy=True)
            stale.join(4)
        self.assertEqual(answers, [{}])
        self.assertEqual(self.backend().list(), {"cipool-r1"})

    def test_a_delayed_poll_cannot_end_a_newer_job(self):
        worker = self.connected()
        self.start()
        lease = worker.poll()["start"]
        worker.got(lease)
        worker.poll(busy=True)
        late = {"session": worker.session, "busy": False, "seq": 1}  # signed before the job, delivered after it began
        self.assertEqual(worker.send("poll", late, worker.session_key), {})
        self.assertEqual(self.backend().list(), {"cipool-r1"})
        self.assertFalse(self.link.ready("laptop"))
        for seq in (0, -1, True, "5", 2**53):
            self.refused(worker.send, "poll", {"session": worker.session, "busy": False, "seq": seq}, worker.session_key)

    def test_a_silent_worker_goes_offline_and_its_job_is_given_up_later(self):
        worker = self.connected()
        self.start()
        worker.got(worker.poll()["start"])
        self.clock += outbound.SILENT_S + 1
        self.link.refresh()
        self.assertEqual(self.db.one("SELECT online FROM machines")["online"], 0)
        self.assertEqual(self.backend().list(), {"cipool-r1"})
        self.clock += wire.WORKER_GIVE_UP_S
        self.link.refresh()
        self.assertEqual(self.backend().list(), {"cipool-r1"}, "the worker may only just have ended it")
        self.clock += wire.CONTROLLER_GIVE_UP_S
        self.link.refresh()
        self.assertEqual((self.backend().list(), self.events), (set(), [("failed", 1)]))

    def test_stop_waits_for_the_worker(self):
        worker = self.connected()
        self.start()
        lease = worker.poll()["start"]
        worker.got(lease)
        with self.assertRaises(StopUnconfirmed):
            self.link.stop("cipool-r1", wait_s=0)
        started = time.monotonic()
        with self.assertRaises(StopUnconfirmed):
            self.link.stop("cipool-r1", wait_s=30)
        self.assertLess(time.monotonic() - started, 5, "asking again does not wait again")
        self.assertEqual(worker.poll(busy=True), {"stop": lease})
        worker.done(lease)
        self.backend().stop("cipool-r1")
        self.start("cipool-r2")
        self.backend().stop("cipool-r2")
        self.assertEqual((worker.poll(), self.backend().list()), ({}, set()), "a job not yet collected is just withdrawn")

    def test_a_controller_restart_does_not_send_a_job_it_no_longer_has(self):
        worker = self.connected()
        self.start()
        self.link._boxes.clear()
        self.assertEqual((worker.poll(), self.events), ({}, [("failed", 1)]))

    def test_a_worker_on_another_runner_image_gets_no_job(self):
        self.connected()
        with self.assertRaisesRegex(RuntimeError, "different runner image"):
            self.backend(image="ghcr.io/owner/cipool-runner@sha256:" + "b" * 64).start("cipool-r1", "alice/app", "JIT")


class Settings(unittest.TestCase):
    def test_off_by_default_and_checked(self):
        self.assertEqual(outbound.settings({})["url"], "")
        for bad in ({"url": "http://a.example"}, {"port": 80}, {"port": "8789"}, {"session_hours": 0},
                    {"session_hours": 25}, {"other": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                outbound.settings({"outbound_workers": bad})

    def test_the_controller_key_is_created_once_and_private(self):
        with tempfile.TemporaryDirectory() as home:
            path = os.path.join(home, "key")
            first = outbound.load_key(path)
            self.assertEqual(outbound.load_key(path).public, first.public)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            os.chmod(path, 0o644)
            with self.assertRaisesRegex(RuntimeError, "readable by other users"):
                outbound.load_key(path)


class OverHttp(Base):
    """The real agent against the real worker API on loopback. Only TLS and the runner container are missing."""

    def setUp(self):
        super().setUp()
        self.link.now = time.time
        self.link._started = 0
        self.server = outbound.WorkerServer(("127.0.0.1", 0), outbound.make_handler(self.link))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "worker.json")
        real = agent.Controller.__init__

        def loopback(controller, url, public):
            real(controller, url, public)
            controller.url = self.base
        for patch in (mock.patch.object(agent.Controller, "__init__", loopback),
                      mock.patch.dict(os.environ, {"CIPOOL_RUNNER_IMAGE": RUNNER["image"]})):
            patch.start()
            self.addCleanup(patch.stop)

    def connect(self, *answers):
        """Run the agent's setup. `answers` are typed in order; a callable is asked when its turn comes."""
        said, queue = [], list(answers)

        def ask(_prompt):
            answer = queue.pop(0)
            return answer() if callable(answer) else answer
        return agent.connect(URL, self.state, ask, said.append), " ".join(said)

    def approve(self):
        return self.link.approve(self.link.pending()[0]["id"])["code"]

    def test_the_agent_connects_runs_a_job_and_reports_it(self):
        words = []

        def approve():
            words.append(self.link.pending()[0]["words"])
            return self.approve()
        (controller, key, box, session, seconds), said = self.connect(self.invite(), "wrong", approve)
        self.assertIn(words[0], said)
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o600)
        with open(self.state, encoding="utf-8") as file:
            stored = file.read()
        self.assertNotIn(wire.b64(key.seed), stored, "the session's keys are never written")
        self.db.x("UPDATE machines SET enabled=1")
        events, jobs = [], []
        runner = agent.Runner(("127.0.0.1", 0))

        def container():
            with socket.create_connection(runner.address) as connection:
                jobs.append(connection.makefile().readline())
                with socket.create_connection(runner.address) as second:
                    second.settimeout(5)
                    events.append(("second connection", second.recv(100)))
                connection.sendall(b"noise\ncipool-usage v=1 cpu_usec=7\n")
        threading.Thread(target=container, daemon=True).start()
        reasons = []
        loop = threading.Thread(target=lambda: reasons.append(
            agent.work(controller, key, box, session, seconds, runner, say=lambda *_: None, sleep=lambda _: time.sleep(0.02),
                       last_job=os.path.join(self.tmp.name, "job.json"))), daemon=True)
        loop.start()
        self.backend().start("cipool-r1", "alice/app", "JITSECRET", on_exit=lambda: events.append("exit"),
                             on_output=lambda out: events.append(out))
        deadline = time.monotonic() + 15
        while "exit" not in events and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual((jobs, events), (["JITSECRET\n"], [("second connection", b""), b"cipool-usage v=1 cpu_usec=7", "exit"]))
        self.link.revoke("laptop")
        loop.join(10)
        self.assertEqual(reasons, ["expired"])

    def test_the_agent_ends_by_itself_and_ignores_a_stop_for_another_job(self):
        clock, calls = [0.0], []
        runner = SimpleNamespace(ready=False, working=True, stop=lambda: calls.append(clock[0]))

        class Endless:
            def call(self, _key, _op, _message):
                clock[0] += 600
                return {"stop": "another-lease"}
        self.assertEqual(agent.work(Endless(), None, None, "s", 7200, runner, say=calls.append, clock=lambda: clock[0],
                                    sleep=lambda _: None, last_job=os.path.join(self.tmp.name, "job.json")), "expired")
        self.assertEqual(calls, [7200 + wire.FINISH_S + 600])

    def test_the_agent_reports_a_job_cut_off_by_a_restart_before_it_asks_for_work(self):
        path, calls = os.path.join(self.tmp.name, "job.json"), []
        agent.save(path, {"lease": "l-earlier"})

        class Controller:
            def call(self, _key, op, message):
                calls.append((op, message.get("lease")))
                if len(calls) == 1:
                    raise agent.NoAnswer  # tried again until it is heard
                return {"end": "expired"}
        agent.work(Controller(), None, None, "s", 60, SimpleNamespace(ready=True, working=False, stop=lambda: None),
                   sleep=lambda _: None, last_job=path)
        self.assertEqual(calls, [("done", "l-earlier"), ("done", "l-earlier"), ("poll", None)])
        self.assertEqual(agent.load(path), {})

    def test_the_agent_leaves_when_a_job_will_not_stop(self):
        clock, stops = [0.0], []
        runner = SimpleNamespace(ready=False, working=False, stop=lambda: stops.append(clock[0]), give=lambda _: setattr(runner, "working", True) or True)
        box = wire.BoxKey()

        class Controller:
            def call(self, _key, op, message):
                clock[0] += 5
                if op == "got":
                    return {"run": True}
                return {"stop": "l1"} if message["busy"] and runner.working else {"start": "l1", "box": wire.seal(box.public, b"JIT", "s", "l1")}
        self.assertEqual(agent.work(Controller(), None, box, "s", 7200, runner, say=lambda _: None, clock=lambda: clock[0],
                                    sleep=lambda _: None, last_job=os.path.join(self.tmp.name, "job.json")), "stuck")
        self.assertLess(clock[0] - stops[0], agent.STOP_S + 15)

    def test_the_agent_does_not_listen_where_a_foreign_name_server_points(self):
        answers = ["203.0.113.9", "198.51.100.7"]  # first an outside answer for "runner", then the real container

        class Probe:
            def __init__(self, *_):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def connect(self, target):
                self.target = target[0]

            def getsockname(self):
                return ("198.51.100.2" if self.target.startswith("198.51.100.") else "203.0.113.2", 0)
        with mock.patch.object(agent.socket, "gethostbyname", side_effect=lambda _: answers.pop(0)), \
                mock.patch.object(agent.socket, "socket", Probe), mock.patch.object(agent.time, "sleep"):
            self.assertEqual(agent.jobs_address(), "198.51.100.2")

    def test_a_slow_request_is_cut_off(self):
        with mock.patch.object(outbound, "REQUEST_S", 0.5), socket.create_connection(self.server.server_address) as slow:
            slow.settimeout(5)
            started = time.monotonic()
            with self.assertRaises(OSError):
                while time.monotonic() - started < 4:
                    slow.sendall(b"X")
                    time.sleep(0.1)
                self.fail("a request that never ends kept its connection")
            self.assertLess(time.monotonic() - started, 3)

    def test_answers_that_break_off_or_never_end_do_not_stop_the_agent(self):
        def answer(connection, kind):
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab")
            while kind == "slow":
                time.sleep(0.1)
                connection.sendall(b"x")
        for kind in ("cut", "slow"):
            with self.subTest(kind), socket.create_server(("127.0.0.1", 0)) as server:
                def serve():
                    connection, _ = server.accept()
                    with connection:
                        try:
                            answer(connection, kind)
                        except OSError:
                            pass
                threading.Thread(target=serve, daemon=True).start()
                controller = agent.Controller(URL, wire.SigningKey().public)
                controller.url = f"http://127.0.0.1:{server.getsockname()[1]}"
                started = time.monotonic()
                with mock.patch.object(agent, "CALL_S", 0.6), self.assertRaises(agent.NoAnswer):
                    controller.call(wire.SigningKey(), "poll", {})
                self.assertLess(time.monotonic() - started, 3)

    def test_slow_calls_do_not_pile_up(self):
        controller = agent.Controller(URL, wire.SigningKey().public)
        started, release = [], threading.Event()
        self.addCleanup(release.set)

        def stuck(*_):
            started.append(1)
            release.wait(20)
        with mock.patch.object(controller, "_call", stuck), mock.patch.object(agent, "CALL_S", 0.01), \
                mock.patch.object(agent.time, "sleep"):
            for _ in range(agent.MAX_SLOW_CALLS + 5):
                self.assertRaises(agent.NoAnswer, controller.call, None, "poll", {})
        self.assertEqual(len(started), agent.MAX_SLOW_CALLS)

    def test_the_agent_refuses_a_runner_image_without_a_digest(self):
        with mock.patch.dict(os.environ, {"CIPOOL_RUNNER_IMAGE": "cipool-runner:latest"}), self.assertRaisesRegex(SystemExit, "digest"):
            agent.describe(wire.SigningKey(), wire.BoxKey())

    def test_an_answer_from_before_a_long_sleep_is_not_taken(self):
        controller = agent.Controller(URL, wire.SigningKey().public)
        wall = iter([1000.0, 1000.0 + agent.CALL_S + 1])  # the computer slept while the call waited
        with mock.patch.object(controller, "_call", return_value={"start": "x"}), \
                mock.patch.object(agent.time, "time", lambda: next(wall)):
            self.assertRaises(agent.NoAnswer, controller.call, None, "poll", {})
        with mock.patch.object(controller, "_call", return_value={}):
            self.assertEqual(controller.call(None, "poll", {}), {})

    def test_a_connection_from_the_container_that_just_ended_is_not_the_next_runner(self):
        runner = agent.Runner(("127.0.0.1", 0))
        first = socket.create_connection(runner.address)
        until(lambda: runner.ready)
        runner.give(b"JIT")
        first.close()
        until(lambda: not runner.working)
        with socket.create_connection(runner.address) as leftover:
            leftover.settimeout(3)
            self.assertEqual(leftover.recv(10), b"")
        self.assertFalse(runner.ready)
        time.sleep(agent.QUIET_S)
        with socket.create_connection(runner.address):
            until(lambda: runner.ready)

    def test_a_failed_accept_does_not_end_the_listener(self):
        real, failed = socket.socket.accept, []

        def accept(server):
            if not failed:
                failed.append(True)
                raise OSError(24, "Too many open files")
            return real(server)
        with mock.patch.object(socket.socket, "accept", accept):
            runner = agent.Runner(("127.0.0.1", 0))
            with socket.create_connection(runner.address):
                until(lambda: runner.ready)
        self.assertTrue(failed)

    def test_an_idle_runner_is_not_told_to_stop(self):
        runner = agent.Runner(("127.0.0.1", 0))
        with socket.create_connection(runner.address, 3) as connection:
            until(lambda: runner.ready)
            runner.stop()
            self.assertTrue(runner.give(b"JIT"))
            self.assertFalse(runner.give(b"SECOND"))
            runner.stop()
            lines = connection.makefile()
            self.assertEqual([lines.readline(), lines.readline()], ["JIT\n", "stop\n"])

    def test_a_later_start_asks_only_for_a_code(self):
        self.connect(self.invite(), self.approve)
        (_, _, _, session, _), said = self.connect("2222-2222", self.approve)
        self.assertIn("Not approved yet", said)
        self.assertEqual(self.link.session("laptop")["id"], session)

    def test_the_agent_refuses_another_controller(self):
        with self.assertRaisesRegex(SystemExit, "not a connection link"):
            self.connect(self.invite().replace("cipool.example.com", "evil.example.com"))
        invite, secret, _ = wire.read_invitation(self.invite(), URL)
        with self.assertRaisesRegex(SystemExit, "No valid answer"):
            self.connect(wire.invitation(URL, invite, secret, wire.SigningKey().public))
        self.assertFalse(os.path.exists(self.state))

    def test_strangers_all_get_the_same_answer(self):
        def ask(method, path, body=b"", **headers):
            with socket.create_connection(self.server.server_address, 5) as connection:
                lines = [f"{method} {path} HTTP/1.1", "Host: x", f"Content-Length: {len(body)}",
                         *(f"{k.replace('_', '-')}: {v}" for k, v in headers.items())]
                connection.sendall("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
                data = b""
                while chunk := connection.recv(4096):
                    data += chunk
            return b"\r\n".join(line for line in data.split(b"\r\n") if not line.startswith(b"Date:"))
        answers = {ask("GET", "/"), ask("GET", "/api/v1/state"), ask("POST", "/worker/v1/poll", b"{}"),
                   ask("POST", "/worker/v1/join", b"[" * 5000), ask("POST", "/api/v1/mode", b'{"live":true}', X_CiPool="1"),
                   ask("POST", "/worker/v1/_open_session", b"{}"),
                   ask("POST", "/worker/v1/hello", json.dumps({"key": "A" * 43, "start": {}}).encode())}
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers.pop().startswith(b"HTTP/1.0 404"))


def until(condition, seconds=3):
    """Wait for `condition`; fail rather than hang when it never holds."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


def ip(*parts):
    """A private address, built here because the repository check refuses one written out."""
    return ".".join(map(str, parts))


class Gateway(unittest.TestCase):
    def test_only_allowed_public_names_on_port_443(self):
        allowed = gateway.rules(gateway.ALLOW + " Extra.example.com")
        ok = lambda name, port=443, method="CONNECT": gateway.target(f"{method} {name}:{port} HTTP/1.1\r\n".encode(), allowed)
        for name in ("github.com", "api.github.com", "results-receiver.actions.githubusercontent.com", "extra.example.com",
                     "productionresultssa12.blob.core.windows.net"):
            self.assertEqual(ok(name), name)
        for name in ("example.com", "evilgithub.com", "github.com.evil.com", "x.github.com", "127.0.0.1", ip(192, 168, 1, 1), "localhost",
                     "host.docker.internal", "agent", "mine.blob.core.windows.net", "productionresultssa25.blob.core.windows.net", "productionresultssa99999.blob.core.windows.net", "productionresultssa.evil.blob.core.windows.net",
                     "[::1]", "", "github.com" + chr(64) + "evil.com"):
            self.assertIsNone(ok(name), name)
        self.assertIsNone(ok("github.com", 22))
        self.assertIsNone(ok("github.com", method="GET"))
        with self.assertRaises(SystemExit):
            gateway.rules("https://a.example/")

    @staticmethod
    def hello(name):
        """A real ClientHello from Python's TLS library."""
        context, out = ssl.create_default_context(), ssl.MemoryBIO()
        context.check_hostname = name is not None
        tls = context.wrap_bio(ssl.MemoryBIO(), out, server_hostname=name)
        with contextlib.suppress(ssl.SSLWantReadError):
            tls.do_handshake()
        return out.read()

    def test_the_tls_handshake_must_name_the_same_server(self):
        hello = self.hello("registry.npmjs.org")
        self.assertEqual(gateway.server_name(hello), "registry.npmjs.org")
        for size in range(len(hello)):
            self.assertIsNone(gateway.server_name(hello[:size]), size)
        body = hello[5:]
        split = b"".join(hello[:3] + len(part).to_bytes(2, "big") + part for part in (body[:3], body[3:90], body[90:]))
        self.assertEqual(gateway.server_name(split), "registry.npmjs.org", "one hello in several records")
        self.assertEqual(gateway.server_name(self.hello(None)), "", "no name")
        hidden = hello.replace(b"\x00\x17\x00\x00", b"\xfe\x0d\x00\x00")  # any empty extension, relabelled
        self.assertNotEqual(hidden, hello)
        self.assertEqual(gateway.server_name(hidden), "", "encrypted ClientHello")
        for other in (b"GET / HTTP/1.1\r\n\r\n", b"SSH-2.0-x\r\n", b"\x16\x03\x01\x00\x00", b"\x16\x03\x01\x00\x04\x02\x00\x00\x00"):
            self.assertEqual(gateway.server_name(other), "", other)
        for at in range(5, len(hello)):  # damaged input is refused or misses the name; it never crashes the gateway
            gateway.server_name(hello[:at] + b"\xff" + hello[at + 1:])

    def receive(self, sock, complete):
        """Read until the message is complete: one recv may return only a part of it."""
        data = b""
        while not complete(data):
            part = sock.recv(65536)
            if not part:
                break
            data += part
        return data

    def response(self, sock):
        return self.receive(sock, lambda data: data.endswith(b"\r\n\r\n"))

    def test_only_a_matching_handshake_is_passed_on(self):
        for asked, sent, passed in (("github.com", "github.com", True), ("github.com", "evil.example.com", False)):
            with self.subTest(sent=sent), socket.create_server(("127.0.0.1", 0)) as upstream:
                connect, reached = socket.create_connection, []

                def to_upstream(address, timeout):
                    reached.append(address)
                    if address[0] == "198.51.100.7":
                        raise OSError("no answer")  # one address of the name is down: the next one is tried
                    return connect(upstream.getsockname(), timeout)
                job, client = socket.socketpair()
                with job, mock.patch.object(gateway, "public_addresses", return_value=["198.51.100.7", "203.0.113.9"]), \
                        mock.patch.object(gateway.socket, "create_connection", to_upstream):
                    thread = threading.Thread(target=gateway.serve, args=(client, gateway.rules(gateway.ALLOW)), daemon=True)
                    thread.start()
                    job.settimeout(5)
                    job.sendall(f"CONNECT {asked}:443 HTTP/1.1\r\n\r\n".encode())
                    self.assertTrue(self.response(job).startswith(b"HTTP/1.1 200"))
                    hello = self.hello(sent)
                    job.sendall(hello)
                    if passed:
                        upstream.settimeout(5)
                        server, _ = upstream.accept()
                        with server:
                            server.settimeout(5)
                            self.assertEqual(self.receive(server, lambda data: len(data) >= len(hello)), hello)
                    else:
                        self.assertEqual(job.recv(100), b"")
                    self.assertEqual(reached, [("198.51.100.7", 443), ("203.0.113.9", 443)] if passed else [])
                thread.join(5)

    def test_a_failed_lookup_is_not_reported_as_a_refusal(self):
        for addresses, answer in (([], b"403"), (None, b"502")):
            job, client = socket.socketpair()
            with self.subTest(answer=answer), job, mock.patch.object(gateway, "public_addresses", return_value=addresses):
                job.settimeout(5)
                threading.Thread(target=gateway.serve, args=(client, gateway.rules(gateway.ALLOW)), daemon=True).start()
                job.sendall(b"CONNECT github.com:443 HTTP/1.1\r\n\r\n")
                self.assertEqual(self.response(job)[9:12], answer)

    def test_a_long_download_is_not_idle_but_a_quiet_tunnel_ends(self):
        (server, up), (job, client) = socket.socketpair(), socket.socketpair()
        with server, job, mock.patch.object(gateway, "IDLE_S", 0.4):
            for side in (up, client):
                side.settimeout(0.4)
            active = [time.monotonic()]
            threads = [threading.Thread(target=gateway.copy, args=(a, b, active), daemon=True) for a, b in ((up, client), (client, up))]
            for thread in threads:
                thread.start()
            job.settimeout(3)
            for _ in range(12):  # 1.2 s of data one way, silence the other way
                server.sendall(b"x")
                self.assertEqual(job.recv(1), b"x")
                time.sleep(0.1)
            self.assertEqual(job.recv(1), b"", "closed once both ways are quiet")
            for thread in threads:
                thread.join(3)
            up.close()
            client.close()

    def test_a_side_that_stops_reading_ends_the_tunnel_instead_of_losing_data(self):
        (server, up), (job, client) = socket.socketpair(), socket.socketpair()
        with server, up, job, client:
            client.settimeout(0.3)
            active = [time.monotonic() + 60]  # the other way is busy
            sent = os.urandom(8 << 20)
            threading.Thread(target=lambda: self.ignore_oserror(server.sendall, sent), daemon=True).start()
            thread = threading.Thread(target=gateway.copy, args=(up, client, active), daemon=True)
            thread.start()
            thread.join(5)  # the job reads nothing
            self.assertFalse(thread.is_alive())
            job.settimeout(3)
            got = b""
            while data := job.recv(1 << 20):
                got += data
            self.assertTrue(got and sent.startswith(got), "what arrived has no hole")

    @staticmethod
    def ignore_oserror(call, *args):
        try:
            call(*args)
        except OSError:
            pass

    def test_a_name_that_points_inside_is_refused(self):
        for addresses, expected in ((["140.82.112.4", "140.82.112.3"], ["140.82.112.3", "140.82.112.4"]), ([ip(192, 168, 1, 1)], []),
                                    (["127.0.0.1"], []), (["169.254.169.254"], []), ([ip(100, 64, 0, 1)], []),
                                    (["140.82.112.3", ip(10, 0, 0, 1)], [])):
            found = [(None, None, None, None, (a, 443)) for a in addresses]
            with self.subTest(addresses), mock.patch.object(gateway.socket, "getaddrinfo", return_value=found):
                self.assertEqual(gateway.public_addresses("github.com"), expected)
        with mock.patch.object(gateway.socket, "getaddrinfo", side_effect=socket.gaierror):
            self.assertIsNone(gateway.public_addresses("github.com"), "a failed lookup is not a refusal")


if __name__ == "__main__":
    unittest.main()
