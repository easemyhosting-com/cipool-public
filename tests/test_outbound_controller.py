"""Outbound workers in the controller: dispatch, cleanup, the dashboard API, the CLI and live mode.

Simulated: GitHub is a fake and the worker is a test client that speaks the real protocol."""
import contextlib
import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest import mock

from cipool import cli, outbound, readiness, server, workerlink as wire
from cipool.engine import Engine
from test_cipool import NOW, add_repo, make_engine, queue_job
from test_outbound import URL, Worker


class Controller(unittest.TestCase):
    def setUp(self):
        base, self.db, self.g, sh = make_engine()
        self.addCleanup(self.db.close)
        self.clock = NOW
        cfg = base.cfg
        cfg["outbound_workers"] = {"url": URL}
        self.e = Engine(self.db, gh=base.gh, cfg=cfg, run=sh, now=lambda: self.clock)
        self.e._sync_inventory = lambda: None
        self.link = self.e.outbound
        self.clock += 1
        for name in ("POLL_S", "BUSY_POLL_S"):
            patch = mock.patch.object(wire, name, 0)
            patch.start()
            self.addCleanup(patch.stop)
        add_repo(self.db, "alice/app")
        add_repo(self.db, "alice/other")

    def connect(self):
        worker = Worker(self.link)
        worker.start["image"] = self.e.cfg["runner"]["image"].rpartition("@")[2]
        worker.join(self.link.invite("laptop", ["alice/app"])["link"])
        worker.code(self.link.approve(worker.request)["code"])
        worker.poll()
        return worker

    def enable(self):
        self.db.x("UPDATE machines SET enabled=1 WHERE name='laptop'")

    def runner(self):
        return self.db.one("SELECT * FROM runners ORDER BY rowid DESC LIMIT 1")


class Dispatch(Controller):
    def test_a_queued_job_runs_on_the_worker_and_frees_it(self):
        worker = self.connect()
        queue_job(self.g, "alice/app", 1)
        self.e.tick()
        self.assertEqual(self.e.last_plan[0]["action"], "wait", "a new worker is disabled until the owner enables it")
        self.enable()
        self.e.tick()
        self.assertEqual((self.e.last_plan[0]["action"], self.runner()["machine"]), ("spawn", "laptop"))
        offer = worker.poll()
        self.assertEqual(worker.box_key.open(offer["box"], worker.session, offer["start"]), b"SECRETJIT")
        worker.got(offer["start"])
        self.clock += 15
        worker.poll(busy=True)
        self.e.tick()
        self.assertNotEqual(self.runner()["state"], "gone")
        worker.done(offer["start"], "cipool-usage v=1 memory_peak=7")
        self.g.jobs_[1][0].update(status="completed", conclusion="success", runner_name=self.runner()["name"])
        next(r for r in self.g.runs_["alice/app"] if r["id"] == 1)["status"] = "completed"
        for _ in range(3):
            self.clock += 60
            worker.poll()
            self.e.tick()
        self.assertEqual(self.runner()["state"], "gone")
        self.assertEqual(self.db.one("SELECT memory_peak, workspace, arch FROM runner_measurements"),
                         {"memory_peak": 7, "workspace": "memory", "arch": "arm64"})

    def test_a_worker_that_says_it_is_busy_is_not_offered_a_job(self):
        worker = self.connect()
        self.enable()
        queue_job(self.g, "alice/app", 1)
        worker.poll(busy=True)
        self.e.tick()
        self.assertEqual((self.e.last_plan[0]["action"], self.runner(), self.g.jit_n), ("wait", None, 0))
        worker.poll()
        self.e.tick()
        self.assertEqual(self.e.last_plan[0]["action"], "spawn")

    def test_only_named_repositories_run_there(self):
        self.connect()
        self.enable()
        queue_job(self.g, "alice/other", 1)
        self.e.tick()
        self.assertEqual(self.e.last_plan[0]["action"], "wait")
        self.assertIsNone(self.runner())

    def test_a_worker_that_is_not_connected_is_offline_without_an_alert(self):
        self.connect()
        self.enable()
        queue_job(self.g, "alice/app", 1)
        self.clock += outbound.SILENT_S + 1
        for _ in range(4):
            self.clock += 15
            self.e.tick()
        self.assertEqual(self.e.last_plan[0]["action"], "wait")
        self.clock += 600  # well past the time after which an always-on worker is reported
        self.e.tick()
        self.assertEqual(self.db.q("SELECT kind FROM alerts WHERE kind IN ('machine-down','worker-offline')"), [])

    def test_an_outbound_worker_marked_always_on_is_reported_when_it_stays_away(self):
        self.connect()
        self.enable()
        self.db.x("UPDATE machines SET class='always_on' WHERE kind='outbound'")
        self.clock += outbound.SILENT_S + 1
        self.e.tick()
        self.clock += 299
        self.e.tick()
        self.assertEqual(self.db.q("SELECT kind FROM alerts WHERE kind='worker-offline'"), [])
        self.clock += 1
        self.e.tick()
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='worker-offline' AND resolved_at IS NULL")
        self.assertIn("not connected", alert["detail"])

    def test_a_power_cut_during_a_job_does_not_hold_the_slot(self):
        worker = self.connect()
        self.enable()
        queue_job(self.g, "alice/app", 1)
        self.e.tick()
        lost = self.runner()["name"]
        lease = worker.poll()["start"]
        worker.got(lease)
        # GitHub has not noticed: the runner is offline there, still busy, and cannot be deleted.
        self.g.runners_["alice/app"] = [{"id": 101, "name": lost, "status": "offline", "busy": True}]
        self.g.jobs_[1][0].update(status="in_progress", runner_name=lost)
        next(r for r in self.g.runs_["alice/app"] if r["id"] == 1)["status"] = "in_progress"
        self.clock += 60
        worker.poll(busy=True)
        self.e.tick()
        self.assertEqual(self.runner()["state"], "busy")
        worker.restart()
        worker.start["image"] = self.e.cfg["runner"]["image"].rpartition("@")[2]
        worker.hello()
        worker.code(self.link.approve(worker.request)["code"])
        worker.done(lease)
        queue_job(self.g, "alice/app", 2)
        answers = []
        for _ in range(3):
            self.clock += 15
            answers.append(worker.poll())
            self.e.tick()
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name=?", (lost,))["state"], "gone")
        self.assertIn("start", [key for answer in answers for key in answer], "the next job starts within 45 s of the restart")
        self.assertEqual(self.g.deleted, [], "GitHub refuses to delete a busy runner")

    def test_a_running_job_that_github_calls_busy_keeps_its_slot(self):
        worker = self.connect()
        self.enable()
        queue_job(self.g, "alice/app", 1)
        self.e.tick()
        worker.got(worker.poll()["start"])
        name = self.runner()["name"]
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "status": "online", "busy": True}]
        for _ in range(20):
            self.clock += 30
            worker.poll(busy=True)
            self.e.tick()
        self.assertEqual(self.runner()["state"], "busy")

    def test_a_worker_that_vanishes_during_a_job_does_not_keep_the_slot(self):
        worker = self.connect()
        self.enable()
        queue_job(self.g, "alice/app", 1)
        self.e.tick()
        worker.got(worker.poll()["start"])
        self.g.jobs_[1][0].update(status="completed", conclusion="failure", runner_name=self.runner()["name"])
        next(r for r in self.g.runs_["alice/app"] if r["id"] == 1)["status"] = "completed"
        self.clock += outbound.SILENT_S + 60
        self.e.tick()
        self.assertNotEqual(self.runner()["state"], "gone", "the worker may still be running it")
        self.clock += wire.CONTROLLER_GIVE_UP_S
        for _ in range(3):
            self.clock += 60
            self.e.tick()
        self.assertEqual(self.runner()["state"], "gone")
        self.link.revoke("laptop")
        self.e.remove_worker("laptop")

    def test_tailnet_discovery_leaves_the_worker_alone(self):
        from cipool.machines import sync_machines
        self.connect()
        sync_machines(self.db, lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr=""))
        self.assertEqual(self.db.one("SELECT online FROM machines WHERE name='laptop'"), {"online": 1})

    def test_removing_the_worker_forgets_its_key(self):
        worker = self.connect()
        self.link.revoke("laptop")
        worker.poll()
        self.e.remove_worker("laptop")
        for table in ("machines", "outbound_workers", "outbound_sessions"):
            self.assertEqual(self.db.q(f"SELECT 1 FROM {table} WHERE name='laptop'"), [])
        self.connect()

    def test_a_removal_that_fails_part_way_keeps_the_worker_whole(self):
        self.connect()
        self.link.revoke("laptop")
        self.db.x("CREATE TRIGGER fail BEFORE DELETE ON outbound_sessions BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with self.assertRaises(Exception):
            self.e.remove_worker("laptop")
        self.assertTrue(self.db.q("SELECT 1 FROM machines WHERE name='laptop'"))
        self.db.x("DROP TRIGGER fail")
        self.e.remove_worker("laptop")
        self.assertEqual(self.db.q("SELECT 1 FROM outbound_sessions WHERE name='laptop'"), [])

    def test_removing_the_worker_while_the_feature_is_off_forgets_its_key_too(self):
        worker = self.connect()
        self.link.revoke("laptop")
        self.db.x("INSERT INTO outbound_workers VALUES('laptop', ?, 0)", (worker.key.public,))
        self.e.outbound = None
        self.e.remove_worker("laptop")
        self.assertEqual(self.db.q("SELECT name FROM outbound_workers"), [])
        self.e.outbound = self.link
        worker.restart()
        with self.assertRaises(wire.Refused):
            worker.hello()

    def test_live_mode_refuses_it_until_it_has_its_own_checks(self):
        self.connect()
        self.enable()
        machine = self.db.one("SELECT * FROM machines WHERE name='laptop'")
        self.assertIsNone(readiness.worker_executor(machine, self.e.cfg, self.e.run))
        with mock.patch("cipool.live.checked_workers", return_value=("other",)):
            self.assertEqual(self.e._free_machines(), [])

    def test_same_arch_session_and_disabled_revocation_are_still_lifecycle_events(self):
        worker = self.connect()
        worker.restart()
        worker.hello()
        worker.code(self.link.approve(worker.request)["code"])
        self.link.revoke("laptop", actor="operator", source="cli")
        with self.assertRaises(ValueError):
            self.link.revoke("laptop")
        self.assertEqual(self.db.q("SELECT action, changes FROM machine_changes WHERE changes='{}' ORDER BY id"),
                         [dict(action="outbound-session", changes="{}"), dict(action="outbound-revoke", changes="{}")])

    def test_worker_identity_and_operator_revocation(self):
        worker = self.connect()
        worker.restart()
        worker.start["arch"] = "x64"
        worker.hello()
        worker.code(self.link.approve(worker.request)["code"])
        self.enable()
        self.link.revoke("laptop", actor="operator", source="cli")
        rows = self.db.q("SELECT action, actor, source FROM machine_changes WHERE action LIKE 'outbound-%' ORDER BY id")
        self.assertEqual(rows, [
            dict(action="outbound-add", actor="laptop", source="outbound"),
            dict(action="outbound-session", actor="laptop", source="outbound"),
            dict(action="outbound-revoke", actor="operator", source="cli")])

    def test_the_connection_check_reads_the_session(self):
        self.connect()
        self.assertEqual(self.e.check_machine("laptop")["status"], "ready")
        self.clock += outbound.SILENT_S + 1
        self.assertEqual(self.e.check_machine("laptop")["status"], "unreachable")


class Dashboard(Controller):
    def setUp(self):
        super().setUp()
        self.server = server.serve(self.e, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, path, data=None, **headers):
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        body = None if data is None else json.dumps(data).encode()
        request = urllib.request.Request(url, data=body, headers={"X-CiPool": "1", **headers} if data is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_the_owner_connects_and_revokes_a_worker(self):
        status, invite = self.ask("/api/v1/outbound/invite", {"name": "laptop", "repos": ["alice/app"]})
        self.assertEqual(status, 200)
        worker = Worker(self.link)
        worker.join(invite["link"])
        state = self.ask("/api/v1/state")[1]["outbound"]
        self.assertEqual((state["enabled"], state["requests"][0]["id"]), (True, worker.request))
        self.assertNotIn(wire.read_invitation(invite["link"], URL)[0], json.dumps(state))
        status, approved = self.ask("/api/v1/outbound/approve", {"request": worker.request})
        self.assertIn("session", worker.code(approved["code"]))
        state = self.ask("/api/v1/state")[1]
        self.assertEqual(state["outbound"]["workers"], {"laptop": 8 * 3600})
        self.assertEqual(state["machines"][0]["backend"]["type"], "outbound")
        self.assertNotIn(approved["code"], json.dumps(state))
        self.assertEqual(self.ask("/api/v1/outbound/approve", {"request": worker.request})[0], 409)
        self.assertEqual(self.ask("/api/v1/outbound/revoke", {"name": "laptop"}), (200, {"ok": True}))
        self.assertEqual(worker.poll(), {"end": "expired"})

    def test_bad_and_cross_site_requests_are_refused(self):
        for action, data in (("invite", {"name": "x"}), ("invite", {"name": "x", "repos": ["alice/app"], "more": 1}),
                             ("approve", {"request": 5}), ("revoke", {})):
            self.assertEqual(self.ask(f"/api/v1/outbound/{action}", data)[0], 400)
        self.assertEqual(self.ask("/api/v1/outbound/invite", {"name": "x", "repos": [["a"]]})[0], 409)
        self.assertEqual(self.ask("/api/v1/outbound/forget", {"name": "x"})[0], 404)
        self.assertEqual(self.ask("/api/v1/outbound/revoke", {"name": "x"}, Origin="https://evil.example.com")[0], 403)

    def test_the_owner_changes_its_repositories_but_not_to_all_or_to_more_jobs(self):
        self.connect()
        for change, status in (({"allowed": ""}, 400), ({"allowed": "alice"}, 400), ({"allowed": "alice/app,bob"}, 400), ({"slots": 2}, 400), ({"allowed": "alice/other"}, 200), ({"enabled": True}, 200)):
            self.assertEqual(self.ask("/api/v1/machine", {"name": "laptop", **change})[0], status, change)
        self.assertEqual(self.db.one("SELECT allowed, slots, enabled FROM machines WHERE name='laptop'"),
                         {"allowed": "alice/other", "slots": 1, "enabled": 1})

    def test_the_dashboard_does_not_answer_worker_messages(self):
        self.assertEqual(self.ask("/worker/v1/poll", {"session": "s" * 24, "busy": False})[0], 404)

    def test_off_means_off(self):
        self.e.outbound = None
        self.assertEqual(self.ask("/api/v1/state")[1]["outbound"], {"enabled": False, "requests": [], "workers": {}})
        self.assertEqual(self.ask("/api/v1/outbound/revoke", {"name": "x"})[0], 409)
        self.assertIsNone(server.serve_workers(self.e, "127.0.0.1"))


class CommandLine(Controller):
    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_outbound(self.e, SimpleNamespace(action=args[0], name=args[1], repo=list(args[2:])))
        return out.getvalue()

    def test_the_whole_setup_works_without_the_dashboard(self):
        worker = Worker(self.link)
        worker.join(self.run_cli("invite", "laptop", "alice/app").splitlines()[0])
        listed = self.run_cli("pending", "")
        self.assertIn(worker.request, listed)
        self.assertIn(self.link.pending()[0]["words"], listed)
        self.assertIn("session", worker.code(self.run_cli("approve", worker.request).splitlines()[0]))
        self.assertEqual(self.run_cli("revoke", "laptop"), "ok\n")
        with self.assertRaisesRegex(SystemExit, "unknown outbound worker"):
            self.run_cli("revoke", "laptop")
        self.e.outbound = None
        with self.assertRaisesRegex(SystemExit, "outbound_workers"):
            self.run_cli("pending", "")


if __name__ == "__main__":
    unittest.main()
