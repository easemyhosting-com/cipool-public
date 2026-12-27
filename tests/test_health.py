"""Worker health tests. SIMULATED: fake clock, fake GitHub transport and fake shell. SQLite is real."""
import http.client, json, threading, time, unittest
from contextlib import closing
from types import SimpleNamespace

from test_cipool import NOW, FakeShell, add_machine, add_repo, make_engine
from test_cli import CLITestCase
from cipool import health
from cipool.engine import Engine
from cipool.server import serve
from cipool.machines import _mark_pending, launch_pending

REPO = "alice/app"
HOUR = 3600


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def engine(live=False, cfg_health=None):
    e, db, gh, sh = make_engine(live=live)
    e.now = clock = Clock()
    if cfg_health is not None:
        e.cfg["health"] = cfg_health
    add_repo(db, REPO)
    add_machine(db, "worker-a")
    return e, db, gh, sh, clock


def add_runner(db, name, spawned, machine="worker-a", state="busy", runner_id=None):
    db.x("INSERT INTO runners(name,machine,repo,state,spawned_at,seen_at,runner_id) VALUES(?,?,?,?,?,?,?)",
         (name, machine, REPO, state, spawned, spawned, runner_id))


def beat(db, ts, ok=1, machine="worker-a", detail="27.0|x86_64"):
    db.x("INSERT INTO machine_heartbeats(machine,ts,ok,load1,ram_available_mib,detail) VALUES(?,?,?,?,?,?)",
         (machine, ts, ok, 0.5, 2048, detail))


class FailingShell(FakeShell):
    def __call__(self, cmd, input=None, timeout=60):
        if "docker info" in " ".join(cmd):
            self.cmds.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="down")
        return super().__call__(cmd, input, timeout)


class Heartbeats(unittest.TestCase):
    def test_one_row_per_reconcile_pass(self):
        e, db, _, _, clock = engine()
        e.reconcile_machines()
        clock.t += 15
        e.reconcile_machines()
        rows = db.q("SELECT * FROM machine_heartbeats ORDER BY ts")
        self.assertEqual([(r["machine"], r["ts"], r["ok"]) for r in rows],
                         [("worker-a", NOW, 1), ("worker-a", NOW + 15, 1)])

    def test_capacity_reading_is_recorded(self):
        e, db, _, sh, _ = engine()
        sample = "linux 4\n0.75 0.5 0.4 1/100 1\nMemTotal: 8388608\nMemAvailable: 4194304\n"
        base = sh.__call__

        def run(cmd, input=None, timeout=60):
            if "_NPROCESSORS_ONLN" in " ".join(cmd):
                return SimpleNamespace(returncode=0, stdout=sample, stderr="")
            return base(cmd, input, timeout)
        e.run = run
        e.reconcile_machines()
        row = db.one("SELECT load1, ram_available_mib FROM machine_heartbeats")
        self.assertEqual((row["load1"], row["ram_available_mib"]), (0.75, 4096))

    def test_retention_prunes_rows_older_than_the_window(self):
        e, db, _, _, _ = engine()
        beat(db, NOW - 25 * HOUR)
        beat(db, NOW - 23 * HOUR)
        e.reconcile_machines()
        self.assertEqual([r["ts"] for r in db.q("SELECT ts FROM machine_heartbeats ORDER BY ts")],
                         [NOW - 23 * HOUR, NOW])

    def test_retention_follows_the_settings_table(self):
        e, db, _, _, _ = engine()
        beat(db, NOW - 2 * HOUR)
        db.put("heartbeat_retention_h", "1")
        e.reconcile_machines()
        self.assertEqual([r["ts"] for r in db.q("SELECT ts FROM machine_heartbeats")], [NOW])

    def test_failed_probe_is_recorded_and_counted(self):
        e, db, _, _, clock = engine()
        e.run = FailingShell()
        beat(db, NOW - 2 * HOUR, ok=0, detail=health.PROBE_FAILED)  # outside the hour
        e.reconcile_machines()
        report = e.health_report()["machines"]["worker-a"]
        self.assertEqual(report["heartbeat"]["ok"], 0)
        self.assertEqual(report["heartbeat"]["detail"], health.PROBE_FAILED)
        self.assertEqual(report["failed_probes_1h"], 1)

    def test_backoff_pass_is_recorded_without_a_probe(self):
        e, db, _, sh, _ = engine()
        db.x("UPDATE machines SET backoff_until=? WHERE name='worker-a'", (NOW + 60,))
        e.reconcile_machines()
        self.assertEqual(sh.cmds, [])
        self.assertEqual(db.one("SELECT ok, detail FROM machine_heartbeats"), {"ok": 0, "detail": "backoff"})

    def test_snapshot_adds_health_fields(self):
        e, db, _, _, _ = engine()
        e.reconcile_machines()
        add_runner(db, "cipool-old", NOW - 7 * HOUR)
        state = e.snapshot()
        m = next(x for x in state["machines"] if x["name"] == "worker-a")
        self.assertEqual(m["heartbeat"]["ts"], NOW)
        self.assertEqual(m["failed_probes_1h"], 0)
        self.assertFalse(m["silent"])
        self.assertEqual([x["name"] for x in m["stuck_runners"]], ["cipool-old"])
        self.assertEqual([x["name"] for x in state["stuck_runners"]], ["cipool-old"])
        self.assertEqual(state["health_settings"]["auto_unblock"], {"value": "report", "source": "default"})
        for kept in ("machines", "queue", "alerts", "decisions", "health", "plan"):
            self.assertIn(kept, state)


class Classification(unittest.TestCase):
    LIMIT, STALE = 21600, 300

    def classify(self, spawned_ago, ok_ago, completed=False):
        return health.classify({"spawned_at": NOW - spawned_ago}, NOW,
                               None if ok_ago is None else NOW - ok_ago, self.LIMIT, self.STALE, completed)

    def test_long_running_runner(self):
        self.assertEqual(self.classify(self.LIMIT + 1, 10),
                         ["running 21601s with no job completion (limit 21600s)"])

    def test_silent_worker(self):
        self.assertEqual(self.classify(60, self.STALE + 1), [health.WORKER_SILENT])

    def test_both(self):
        self.assertEqual(self.classify(self.LIMIT + 5, self.STALE + 1),
                         [health.WORKER_SILENT, "running 21605s with no job completion (limit 21600s)"])

    def test_neither(self):
        self.assertEqual(self.classify(self.LIMIT, self.STALE), [])

    def test_completed_job_is_not_stuck_by_age(self):
        self.assertEqual(self.classify(self.LIMIT + 1, 10, completed=True), [])

    def test_no_heartbeat_yet_counts_from_spawn(self):
        self.assertEqual(self.classify(60, None), [])
        self.assertEqual(self.classify(self.STALE + 1, None), [health.WORKER_SILENT])

    def test_report_uses_completed_jobs(self):
        e, db, _, _, _ = engine()
        beat(db, NOW)
        add_runner(db, "cipool-done", NOW - 7 * HOUR)
        add_runner(db, "cipool-hung", NOW - 7 * HOUR)
        db.x("INSERT INTO jobs(id,repo,status,runner_name) VALUES(1,?, 'completed','cipool-done')", (REPO,))
        self.assertEqual([x["name"] for x in e.health_report()["stuck_runners"]], ["cipool-hung"])


class Settings(unittest.TestCase):
    VALUES = {  # key: (config, table, override)
        "heartbeat_retention_h": (12, "6", 2),
        "stale_heartbeat_s": (600, "900", 120),
        "stuck_runner_s": (7200, "3600", 1800),
        "auto_unblock": ("report", "reap", "off"),
    }

    def test_precedence_for_each_key(self):
        for key, (config, table, override) in self.VALUES.items():
            with self.subTest(key=key):
                default = health.DEFAULTS[key]
                self.assertEqual(health.effective({}, {}, {})[key], (default, "default"))
                cfg = {"health": {key: config}}
                self.assertEqual(health.effective(cfg, {}, {})[key], (config, "config"))
                stored = {key: health.validate(key, table)}
                self.assertEqual(health.effective(cfg, stored, {})[key], (stored[key], "settings"))
                self.assertEqual(health.effective(cfg, stored, {key: override})[key], (override, "worker"))

    def test_precedence_through_engine_and_database(self):
        e, db, _, _, _ = engine(cfg_health={"stuck_runner_s": 7200})
        self.assertEqual(e.health_settings()["stuck_runner_s"], {"value": 7200, "source": "config"})
        e.set_health_setting("stuck_runner_s", "3600")
        self.assertEqual(e.health_settings()["stuck_runner_s"], {"value": 3600, "source": "settings"})
        e.set_health_setting("stuck_runner_s", "1800", machine="worker-a")
        self.assertEqual(e.health_settings("worker-a")["stuck_runner_s"], {"value": 1800, "source": "worker"})
        self.assertEqual(e.health_settings()["stuck_runner_s"]["value"], 3600)
        e.set_health_setting("stuck_runner_s", None, machine="worker-a")
        self.assertEqual(db.one("SELECT health_override FROM machines WHERE name='worker-a'")["health_override"], "")
        e.set_health_setting("stuck_runner_s", None)
        self.assertEqual(e.health_settings()["stuck_runner_s"]["source"], "config")

    def test_change_applies_on_next_pass_without_restart(self):
        e, db, _, _, _ = engine()
        beat(db, NOW)
        add_runner(db, "cipool-r", NOW - 2 * HOUR)
        self.assertEqual(e.health_report()["stuck_runners"], [])
        e.set_health_setting("stuck_runner_s", "3600")
        self.assertEqual([x["name"] for x in e.health_report()["stuck_runners"]], ["cipool-r"])

    def test_validation_rejects_bad_input(self):
        bad = [("unknown_key", "1"), ("heartbeat_retention_h", "0"), ("heartbeat_retention_h", "169"),
               ("stale_heartbeat_s", "29"), ("stale_heartbeat_s", "86401"), ("stuck_runner_s", "599"),
               ("stuck_runner_s", "432001"), ("stuck_runner_s", "1.5"), ("stuck_runner_s", "-5"),
               ("stuck_runner_s", True), ("stuck_runner_s", 3600.0), ("auto_unblock", "on"),
               ("auto_unblock", "REAP"), ("auto_unblock", "")]
        for key, value in bad:
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    health.validate(key, value)
        self.assertEqual(health.validate("stuck_runner_s", "3600"), 3600)
        self.assertEqual(health.validate("auto_unblock", "reap"), "reap")

    def test_engine_refuses_bad_config_and_bad_writes(self):
        e, db, _, _, _ = engine()
        for section in ({"auto_unblock": "yes"}, {"nope": 1}, {"stale_heartbeat_s": 5}):
            with self.subTest(section=section), self.assertRaises(ValueError):
                Engine(db, gh=e.gh, cfg={**e.cfg, "health": section}, run=e.run)
        for args in (("nope", "1"), ("auto_unblock", "always"), ("stuck_runner_s", "10")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                e.set_health_setting(*args)
        with self.assertRaises(ValueError):
            e.set_health_setting("stuck_runner_s", "3600", machine="worker-missing")
        self.assertEqual(db.q("SELECT * FROM settings WHERE key<>'apply'"), [])

    def test_invalid_stored_values_fall_through(self):
        e, db, _, _, _ = engine(cfg_health={"auto_unblock": "report"})
        db.put("auto_unblock", "bogus")
        db.x("UPDATE machines SET health_override='not json' WHERE name='worker-a'")
        self.assertEqual(e.health_settings("worker-a")["auto_unblock"], {"value": "report", "source": "config"})
        with self.assertRaises(ValueError):
            health.parse_override('{"auto_unblock": "bogus"}', strict=True)


class RoutingSettings(unittest.TestCase):
    def test_precedence_validation_and_state(self):
        e, db, _, _, _ = engine()
        self.assertEqual(e.routing_settings(), {"pool_without_worker": {"value": "always", "source": "default"}})
        e.cfg["routing"] = {"pool_without_worker": "never"}
        self.assertEqual(e.routing_settings()["pool_without_worker"], {"value": "never", "source": "config"})
        e.set_routing_setting("pool_without_worker", "if-enabled")
        self.assertEqual(e.router.without_worker(), "if-enabled")
        self.assertEqual(e.snapshot()["routing_settings"]["pool_without_worker"]["source"], "settings")
        db.put("pool_without_worker", "bogus")
        self.assertEqual(e.routing_settings()["pool_without_worker"]["source"], "config", "invalid saved text falls through")
        e.set_routing_setting("pool_without_worker", None)
        self.assertIsNone(db.get("pool_without_worker"))
        for args in (("pool_without_worker", "sometimes"), ("nope", "always"), ("nope", None)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                e.set_routing_setting(*args)
        for section in ({"pool_without_worker": "maybe"}, {"nope": "always"}, "always"):
            with self.subTest(section=section), self.assertRaises(ValueError):
                Engine(db, gh=e.gh, cfg={**e.cfg, "routing": section}, run=e.run)

    def test_dashboard_endpoint(self):
        e, db, _, _, _ = engine()
        with serve(e, "127.0.0.1", 0) as server:
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port)) as client:
                    def post(data):
                        client.request("POST", "/api/v1/routing-setting", body=json.dumps(data),
                                       headers={"X-CiPool": "1"})
                        response = client.getresponse()
                        return response.status, json.loads(response.read() or b"{}")
                    self.assertEqual(post({"key": "pool_without_worker", "value": "never"}), (200, {"ok": True}))
                    self.assertEqual(db.get("pool_without_worker"), "never")
                    status, body = post({"key": "pool_without_worker", "value": "sometimes"})
                    self.assertEqual(status, 400)
                    self.assertIn("must be one of", body["error"])
                    self.assertEqual(post({"key": "pool_without_worker"})[0], 400)
                    self.assertEqual(post({"key": "pool_without_worker", "value": 1})[0], 400)
                    self.assertEqual(post({"key": "pool_without_worker", "value": None}), (200, {"ok": True}))
                    self.assertIsNone(db.get("pool_without_worker"))
            finally:
                server.shutdown()
                t.join()


class AutoUnblock(unittest.TestCase):
    def setup(self, mode, live=False):
        e, db, gh, sh, clock = engine(live=live)
        add_machine(db, "worker-b")
        beat(db, NOW)
        beat(db, NOW, machine="worker-b")
        add_runner(db, "cipool-stuck", NOW - 7 * HOUR, runner_id=7)
        add_runner(db, "cipool-fresh", NOW - 60, runner_id=8)
        sh.containers.update({"cipool-stuck", "cipool-fresh"})
        gh.runners_[REPO] = [{"name": "cipool-stuck", "id": 7, "busy": True, "status": "online"},
                             {"name": "cipool-fresh", "id": 8, "busy": True, "status": "online"}]
        if mode is not None:
            e.set_health_setting("auto_unblock", mode)
        self.before = (db.q("SELECT * FROM machines ORDER BY name"), set(sh.containers))
        return e, db, gh, sh

    def docker_rm(self, sh):
        return [c for c in sh.cmds if "docker rm" in " ".join(c)]

    def test_off_changes_nothing(self):
        e, db, gh, sh = self.setup("off")
        report = e.health_pass()
        self.assertEqual([x["name"] for x in report["stuck_runners"]], ["cipool-stuck"])
        self.assertEqual((db.q("SELECT * FROM machines ORDER BY name"), sh.containers), self.before)
        self.assertEqual(self.docker_rm(sh), [])
        self.assertEqual(gh.deleted, [])
        self.assertEqual(db.q("SELECT * FROM decisions"), [])
        self.assertEqual(db.q("SELECT * FROM alerts"), [])

    def test_default_reports_once_without_mutating_runner_or_worker_state(self):
        e, db, gh, sh = self.setup(None, live=True)
        notified = []
        e.notify = lambda *args: notified.append(args)
        self.assertEqual(e.health_settings()["auto_unblock"], {"value": "report", "source": "default"})
        runners_before = db.q("SELECT * FROM runners ORDER BY name")
        e.health_pass()
        e.health_pass()
        alerts = db.q("SELECT kind, key FROM alerts WHERE resolved_at IS NULL")
        self.assertEqual([(a["kind"], a["key"]) for a in alerts], [("stuck-runner", "cipool-stuck")])
        self.assertEqual((db.q("SELECT * FROM machines ORDER BY name"), sh.containers), self.before)
        self.assertEqual(notified, [])
        self.assertEqual(db.q("SELECT * FROM runners ORDER BY name"), runners_before)
        self.assertEqual((self.docker_rm(sh), gh.deleted), ([], []))
        self.assertEqual(db.q("SELECT * FROM decisions"), [])

    def test_report_raises_an_alert_and_changes_nothing(self):
        e, db, gh, sh = self.setup("report")
        e.health_pass()
        alerts = db.q("SELECT kind, key, detail FROM alerts WHERE resolved_at IS NULL")
        self.assertEqual([(a["kind"], a["key"]) for a in alerts], [("stuck-runner", "cipool-stuck")])
        self.assertIn("no job completion", alerts[0]["detail"])
        self.assertEqual((db.q("SELECT * FROM machines ORDER BY name"), sh.containers), self.before)
        self.assertEqual((self.docker_rm(sh), gh.deleted), ([], []))
        self.assertEqual(db.q("SELECT * FROM decisions"), [])

    def test_explicit_live_report_delivers_one_configured_notification(self):
        e, _, _, _ = self.setup("report", live=True)
        notified = []
        e.notify = lambda *args: notified.append(args)
        e.health_pass()
        e.health_pass()
        self.assertEqual([alert[:2] for alert in notified], [("stuck-runner", "cipool-stuck")])

    def test_explicit_live_report_notifies_for_an_existing_default_alert_once(self):
        e, db, _, _ = self.setup(None, live=True)
        notified = []
        e.notify = lambda *args: notified.append(args)
        e.health_pass()
        self.assertEqual(notified, [])
        e.set_health_setting("auto_unblock", "report")
        e.health_pass()
        e.health_pass()
        self.assertEqual([alert[:2] for alert in notified], [("stuck-runner", "cipool-stuck")])
        self.assertEqual(len(db.q("SELECT id FROM alerts WHERE resolved_at IS NULL")), 1)

    def test_reap_removes_only_the_stuck_container_and_records_it(self):
        e, db, gh, sh = self.setup("reap", live=True)
        e.health_pass()
        self.assertEqual(sh.containers, {"cipool-fresh"})
        self.assertEqual([c[-1] for c in self.docker_rm(sh)], ["docker rm -f -v cipool-stuck"])
        self.assertEqual([p for p in gh.deleted], [f"/repos/{REPO}/actions/runners/7"])
        states = {r["name"]: r["state"] for r in db.q("SELECT name, state FROM runners")}
        self.assertEqual(states, {"cipool-stuck": "gone", "cipool-fresh": "busy"})
        decision = db.one("SELECT * FROM decisions")
        self.assertEqual((decision["target"], decision["applied"]), ("reap", 1))
        self.assertIn("auto_unblock reaped cipool-stuck on worker-a", decision["reason"])
        self.assertEqual(db.q("SELECT * FROM machines ORDER BY name"), self.before[0])
        self.assertIsNone(db.one("SELECT 1 FROM alerts WHERE kind='stuck-runner' AND resolved_at IS NULL"))

    def test_reap_drains_a_silent_worker_without_touching_it(self):
        e, db, gh, sh = self.setup("reap")
        db.x("DELETE FROM machine_heartbeats WHERE machine='worker-a'")
        beat(db, NOW - 600)
        e.health_pass()
        enabled = {m["name"]: m["enabled"] for m in db.q("SELECT name, enabled FROM machines")}
        self.assertEqual(enabled, {"worker-a": 0, "worker-b": 1})
        self.assertEqual(db.q("SELECT machine FROM machine_changes WHERE action='auto-drain'"),
                         [{"machine": "worker-a"}])
        self.assertEqual((sh.cmds, gh.deleted), ([], []))
        self.assertTrue(db.one("SELECT 1 FROM alerts WHERE kind='worker-silent' AND key='worker-a'"))
        decisions = db.q("SELECT target, reason FROM decisions")
        self.assertEqual(len(decisions), 1)  # one drain row although two runners are on the worker
        self.assertEqual(decisions[0]["target"], "drain")

    def test_per_worker_override_limits_reaping_to_that_worker(self):
        e, db, gh, sh = self.setup(None)
        e.set_health_setting("auto_unblock", "reap", machine="worker-b")
        e.health_pass()
        self.assertEqual(self.docker_rm(sh), [])

    def test_reap_in_dry_run_records_once_and_changes_nothing(self):
        e, db, gh, sh = self.setup("reap", live=False)
        e.tick()
        e.tick()
        self.assertIn("cipool-stuck", sh.containers)
        self.assertIn("cipool-fresh", sh.containers)
        self.assertEqual(gh.deleted, [])
        decision = db.one("SELECT target, applied, reason FROM decisions")
        self.assertEqual((decision["target"], decision["applied"]), ("reap", 0))
        self.assertIn("in dry run", decision["reason"])
        self.assertEqual(len(db.q("SELECT 1 FROM decisions")), 1)

    def test_retry_after_deregistration_does_not_resend_the_old_id(self):
        e, db, gh, sh = self.setup("reap", live=True)
        gh.runners_[REPO] = [{"name": "cipool-stuck", "id": 7, "busy": False}]
        base = sh.__call__

        def docker_rm_fails(cmd, input=None, timeout=60):
            if "docker rm" in " ".join(cmd):
                return SimpleNamespace(returncode=1, stdout="", stderr="busy")
            return base(cmd, input, timeout)
        e.run = docker_rm_fails
        machine = db.one("SELECT * FROM machines WHERE name='worker-a'")
        with self.assertRaises(RuntimeError):
            e._cleanup_runner(db.one("SELECT * FROM runners WHERE name='cipool-stuck'"), machine)
        self.assertEqual(len(gh.deleted), 1)
        gh.runners_[REPO] = []  # GitHub no longer lists the runner
        e.run = base
        self.assertTrue(e._cleanup_runner(db.one("SELECT * FROM runners WHERE name='cipool-stuck'"), machine))
        self.assertEqual(len(gh.deleted), 1)
        self.assertEqual(db.one("SELECT state FROM runners WHERE name='cipool-stuck'")["state"], "gone")

    def test_cleanup_keeps_runner_reserved_while_its_launch_is_pending(self):
        e, db, gh, sh = self.setup("reap", live=True)
        gh.runners_[REPO] = []
        machine = db.one("SELECT * FROM machines WHERE name='worker-a'")
        row = db.one("SELECT * FROM runners WHERE name='cipool-stuck'")
        _mark_pending("cipool-stuck", 1)
        try:
            self.assertTrue(launch_pending("cipool-stuck"))
            self.assertFalse(e._cleanup_runner(row, machine))
            self.assertEqual(db.one("SELECT state FROM runners WHERE name='cipool-stuck'")["state"], "stopping")
        finally:
            _mark_pending("cipool-stuck", -1)
        self.assertFalse(launch_pending("cipool-stuck"))
        self.assertTrue(e._cleanup_runner(row, machine))
        self.assertEqual(db.one("SELECT state FROM runners WHERE name='cipool-stuck'")["state"], "gone")

    def test_failed_cleanup_keeps_the_row_and_records_it(self):
        e, db, gh, sh = self.setup("reap", live=True)
        base = sh.__call__

        def run(cmd, input=None, timeout=60):
            text = " ".join(cmd)
            if "docker rm" in text:
                return SimpleNamespace(returncode=1, stdout="", stderr="busy")
            return base(cmd, input, timeout)
        e.run = run
        e.health_pass()
        self.assertEqual(db.one("SELECT state FROM runners WHERE name='cipool-stuck'")["state"], "stopping")
        self.assertEqual(gh.deleted, [])
        decision = db.one("SELECT target, applied FROM decisions")
        self.assertEqual((decision["target"], decision["applied"]), ("reap", 0))
        e.health_pass()
        self.assertEqual(len(db.q("SELECT 1 FROM decisions")), 1)


class ManualUnblock(unittest.TestCase):
    def test_refused_in_dry_run_and_changes_nothing(self):
        e, db, gh, sh, _ = engine(live=False)
        beat(db, NOW)
        add_runner(db, "cipool-fresh", NOW - 60, runner_id=8)
        sh.containers.add("cipool-fresh")
        self.assertIn("dry run", e.unblock("cipool-fresh", force=True))
        self.assertIn("cipool-fresh", sh.containers)
        self.assertEqual(gh.deleted, [])

    def test_refuses_runner_that_is_not_stuck_unless_forced(self):
        e, db, gh, sh, _ = engine(live=True)
        beat(db, NOW)
        add_runner(db, "cipool-fresh", NOW - 60, runner_id=8)
        sh.containers.add("cipool-fresh")
        self.assertIn("not classified stuck", e.unblock("cipool-fresh"))
        self.assertIn("cipool-fresh", sh.containers)
        self.assertIsNone(e.unblock("cipool-fresh", force=True))
        self.assertNotIn("cipool-fresh", sh.containers)
        self.assertIn("operator reaped cipool-fresh", db.one("SELECT reason FROM decisions")["reason"])

    def test_unknown_runner(self):
        e, *_ = engine(live=True)
        self.assertEqual(e.unblock("cipool-none"), "unknown runner cipool-none")


class HealthCLI(CLITestCase):
    def test_unblock_refuses_a_runner_that_is_not_stuck(self):
        db = self.seed()
        db.x("UPDATE runners SET spawned_at=?", (time.time(),))
        db.x("UPDATE machines SET probe_checked_at=?", (time.time(),))
        code, out, _ = self.run_cli("unblock", "r2")
        self.assertEqual(code, "error: r2 is not classified stuck; use --force to reap it anyway")
        self.assertEqual(db.one("SELECT state FROM runners WHERE name='r2'")["state"], "idle")

    def test_settings_get_set_unset(self):
        self.seed()
        self.assertEqual(self.run_cli("settings", "set", "auto_unblock")[0], "error: settings set needs a VALUE")
        self.assertIn("unknown setting", self.run_cli("settings", "set", "nope", "1")[0])
        self.assertIn("auto_unblock must be one of", self.run_cli("settings", "set", "auto_unblock", "on")[0])
        self.assertEqual(self.run_cli("settings", "set", "auto_unblock", "report")[:2], (0, "ok\n"))
        code, out, _ = self.run_cli("settings", "get", "auto_unblock")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"auto_unblock +report +settings")
        self.run_cli("settings", "set", "stuck_runner_s", "3600", "--machine", "worker-a")
        _, out, _ = self.run_cli("settings", "get", "--machine", "worker-a")
        self.assertRegex(out, r"stuck_runner_s +3600 +worker")
        self.run_cli("settings", "unset", "auto_unblock")
        _, out, _ = self.run_cli("settings", "get", "auto_unblock")
        self.assertRegex(out, r"auto_unblock +report +default")

    def test_routing_setting_get_set_unset(self):
        self.seed()
        _, out, _ = self.run_cli("settings", "get")
        self.assertRegex(out, r"pool_without_worker +always +default")
        self.assertIn("pool_without_worker must be one of", self.run_cli("settings", "set", "pool_without_worker", "x")[0])
        self.assertIn("no worker override",
                      self.run_cli("settings", "set", "pool_without_worker", "never", "--machine", "worker-a")[0])
        self.assertEqual(self.run_cli("settings", "set", "pool_without_worker", "if-enabled")[:2], (0, "ok\n"))
        _, out, _ = self.run_cli("settings", "get", "pool_without_worker")
        self.assertRegex(out, r"pool_without_worker +if-enabled +settings")
        self.assertEqual(self.run_cli("settings", "unset", "pool_without_worker")[:2], (0, "ok\n"))
        _, out, _ = self.run_cli("settings", "get", "pool_without_worker")
        self.assertRegex(out, r"pool_without_worker +always +default")

    def test_health_table(self):
        db = self.seed()
        db.x("INSERT INTO machine_heartbeats(machine,ts,ok,load1,ram_available_mib,detail) VALUES(?,?,?,?,?,?)",
             ("worker-a", time.time(), 1, 0.25, 1024, "ok"))
        code, out, _ = self.run_cli("health")
        self.assertEqual(code, 0)
        self.assertIn("worker-a", out)
        self.assertIn("1024", out)
        self.assertIn("auto_unblock: report (from default)", out)


if __name__ == "__main__":
    unittest.main()
