"""CLI tests. SIMULATED: GitHub, SSH/Docker, FleetHub and the HTTP server are faked.
The SQLite database, config loading, change validation and workflow linting are real."""
import contextlib, io, json, os, runpy, signal, sqlite3, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import cli, readiness
from cipool.db import DB
from cipool.engine import Engine

DIGEST = "ghcr.io/example/runner@sha256:" + "a" * 64
GOOD_RUNNER = f'[runner]\nimage = "{DIGEST}"\nentrypoint = "/usr/local/bin/cipool-runner"\nuid = 1000\ngid = 1000\n'


LIVE_PHRASE = "GO LIVE acct-one/app worker-a"
LIVE_CONFIG = GOOD_RUNNER + (
    '\n[readiness]\nrepository = "acct-one/app"\nworker = "worker-a"\n'
    'egress_targets = ["lan=192.0.2.11:443"]\n'
)
PASSING = {"docker_binding": ["unix:///run/docker.sock", "fixture"], "checks": [readiness.result("synthetic", "controller", "pass", "simulation", "Verified.")]}

HUB = '[fleethub]\nurl = "https://fleethub.example"\n[fleethub.machines]\nworker-a = "res_synthetic01"\n'


class FakeApp:
    def __init__(self, configured=True, installs=None, fail=None):
        self._configured, self._installs, self._fail = configured, installs or [], fail
        self.polled = []

    def configured(self): return self._configured
    def config(self): return {"slug": "example-app", "app_id": 42}
    def status(self, owners): return {"configured": self._configured, "slug": "example-app", "owners": {}}

    def installations(self):
        if self._fail:
            raise self._fail
        return self._installs

    def device_start(self):
        return {"verification_uri": "https://github.example/login/device", "user_code": "ABCD-1234"}

    def device_poll(self, dev, owner):
        self.polled.append((dev["user_code"], owner))
        return owner


class FakeTokens:
    def __init__(self, app=None):
        self.app = app

    def kind(self, owner, purpose="repo"):
        return {"repo": "app", "plan": "pat"}[purpose]


class HTTPStatusError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


class FakeGH:
    rate = {}

    def __init__(self, app=None):
        self.tokens = FakeTokens(app)
        self.billing_fail = {}
        self.billing_calls = []

    def check_token(self, login):
        return (200 if login == "acct-one" else 401), None

    def billing_usage(self, login, year, month):
        self.billing_calls.append((login, year, month))
        if login in self.billing_fail:
            raise self.billing_fail[login]
        return {}


class CLITestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "cipool.db")
        self.cfg_path = os.path.join(self.tmp.name, "config.toml")
        self.write_config("")
        self.gh = FakeGH(FakeApp())
        self.engines = []

    def write_config(self, text):
        with open(self.cfg_path, "w") as f:
            f.write(text)

    def db(self):
        return DB(self.db_path)

    def seed(self):
        db = self.db()
        db.x("INSERT INTO owners(login, enabled, token_ok, last_target, used, allowance_minutes) VALUES('acct-one',1,1,'pool',12.4,2000)")
        db.x("INSERT INTO owners(login, enabled, token_ok) VALUES('acct-two',1,0)")
        db.x("INSERT INTO owners(login, enabled) VALUES('acct-off',0)")
        db.x("INSERT INTO repos(full_name, owner, name, private, enabled, priority, ci_runner) VALUES('acct-one/app','acct-one','app',1,1,7,'pool')")
        db.x("INSERT INTO repos(full_name, owner, name, private) VALUES('acct-one/site','acct-one','site',0)")
        db.x("INSERT INTO repos(full_name, owner, name, private, archived) VALUES('acct-one/old','acct-one','old',1,1)")
        db.x("INSERT INTO machines(name, host, enabled, online, slots, class, os) VALUES('worker-a','192.0.2.1',1,1,2,'always_on','linux')")
        db.x("INSERT INTO machines(name, host, enabled, online, slots) VALUES('worker-b','192.0.2.2',0,0,0)")
        db.x("INSERT INTO runners(name, machine, repo, state) VALUES('r1','worker-a','acct-one/app','busy')")
        db.x("INSERT INTO runners(name, machine, repo, state) VALUES('r2','worker-a','acct-one/app','idle')")
        now = time.time()
        db.x("INSERT INTO jobs(id, repo, job_name, status, labels, created_at) VALUES(101,'acct-one/app','build','queued','[]',?)", (now - 30,))
        db.x("INSERT INTO jobs(id, repo, job_name, status, labels, created_at, runner_name) VALUES(102,'acct-one/app','test','in_progress','[]',NULL,'r1')")
        db.x("INSERT INTO alerts(ts, kind, key, detail) VALUES(?, 'machine-down', 'worker-b', 'worker-b unreachable')", (now,))
        db.x("INSERT INTO alerts(ts, kind, key, detail, resolved_at) VALUES(?, 'old', 'x', 'fixed already', ?)", (now, now))
        db.x("INSERT INTO decisions(ts, owner, repo, target, reason, applied) VALUES(?, 'acct-one', 'acct-one/app', 'pool', ?, 1)",
             (now, "R" * 100))
        return db

    def seed_live_scope(self):
        db = self.db()
        db.x("INSERT INTO owners(login) VALUES('acct-one')")
        db.x("""INSERT INTO repos(full_name,owner,private,enabled,workflow_verified)
                VALUES('acct-one/app','acct-one',1,1,1)""")
        db.x("INSERT INTO machines(name,kind,enabled,slots) VALUES('worker-a','local',1,1)")
        self.write_config(LIVE_CONFIG)
        return db

    def approve_live(self):
        self.seed_live_scope()
        with mock.patch.object(readiness, "report", return_value=PASSING):
            code, _, _ = self.run_cli("mode", "live", "--confirm-live", LIVE_PHRASE)
        self.assertEqual(code, 0)

    def make_engine(self, db, cfg=None):
        self.assertEqual(db.path, os.path.realpath(self.db_path))
        e = Engine(db, gh=self.gh, cfg=cfg, run=mock.Mock(side_effect=AssertionError("no shell in tests")))
        self.engines.append(e)
        if hasattr(self, "on_engine"):
            self.on_engine(e)
        return e

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(cli, "Engine", side_effect=self.make_engine), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["--db", self.db_path, "--config", self.cfg_path, *argv])
            except SystemExit as ex:
                code = ex.code
        return code, out.getvalue(), err.getvalue()


class HelperTests(unittest.TestCase):
    def test_dur_formats_seconds_minutes_hours_and_clamps_negative(self):
        self.assertEqual(cli._dur(-5), "0s")
        self.assertEqual(cli._dur(89), "89s")
        self.assertEqual(cli._dur(90), "1m")
        self.assertEqual(cli._dur(5399), "89m")
        self.assertEqual(cli._dur(5400), "1.5h")

    def test_table_aligns_columns_and_reports_empty(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._table([], ["a"])
            cli._table([{"a": "xx", "b": 1}, {"a": "y"}], ["a", "b"])
        self.assertEqual(out.getvalue().splitlines(), ["(none)", "a   b", "xx  1", "y    "])


class ReadCommandTests(CLITestCase):
    def test_readiness_requires_explicit_repository_and_worker_scope(self):
        code, _, errors = self.run_cli("readiness")
        self.assertEqual(code, "Set --repo and --worker, or use --configured.")
        self.assertEqual(errors, "")

    def test_status_summarises_enabled_owners_machines_queue_and_open_alerts(self):
        self.seed()
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("mode: dry run (no runner starts or routing writes)", out)
        self.assertRegex(out, r"acct-one\s+user\s+pool\s+12\s+2000\s+ok")
        self.assertRegex(out, r"acct-two\s+user\s+\?\s+\?\s+2000\s+BAD")
        self.assertNotIn("acct-off", out)
        self.assertRegex(out, r"worker-a\s+online\s+2\s+1\s+1\s+always_on")
        self.assertNotIn("worker-b  ", out)
        self.assertIn("queue: 1 queued, 1 running", out)
        self.assertIn("open alerts: 1", out)
        self.assertIn("  ! machine-down: worker-b unreachable", out)
        self.assertNotIn("fixed already", out)

    def test_status_reports_live_mode(self):
        self.approve_live()
        _, out, _ = self.run_cli("status")
        self.assertIn("mode: LIVE", out)
        self.assertIn("queue: 0 queued, 0 running", out)

    def test_queue_lists_jobs_with_age_and_boost(self):
        db = self.seed()
        db.x("UPDATE jobs SET priority_until=? WHERE id=101", (time.time() + 600,))
        db.x("UPDATE jobs SET pr_number=41, head_branch='feature/x',"
             " html_url='https://github.com/acct-one/app/actions/runs/1/job/101' WHERE id=101")
        db.x("UPDATE jobs SET head_branch='feature/y' WHERE id=102")
        _, out, _ = self.run_cli("queue")
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["id", "pri", "repo", "pr", "job", "state", "age", "runner", "link"])
        self.assertRegex(lines[1], r"^101\s+boosted\s+acct-one/app\s+#41\s+build\s+queued\s+3\ds\s+"
                                   r"https://github\.com/acct-one/app/actions/runs/1/job/101\s*$")
        self.assertRegex(lines[2], r"^102\s+7\s+acct-one/app\s+feature/y\s+test\s+in_progress\s+r1\s*$")

    def test_unmonitored_jobs_are_separate_from_queue_counts(self):
        db = self.seed()
        db.x("UPDATE repos SET enabled=0")
        db.x("UPDATE runners SET state='gone'")
        _, status, _ = self.run_cli("status")
        self.assertIn("queue: 0 queued, 0 running", status)
        self.assertIn("2 unmonitored", status)
        _, queue, _ = self.run_cli("queue")
        self.assertIn("Unmonitored jobs", queue)
        self.assertRegex(queue, r"102\s+acct-one/app\s+test\s+in_progress")

    def test_machines_lists_all_machines(self):
        self.seed()
        _, out, _ = self.run_cli("machines")
        self.assertRegex(out, r"worker-a\s+yes\s+2\s+yes\s+always_on\s+192\.0\.2\.1\s+linux")
        self.assertRegex(out, r"worker-b\s+no\s+0\s+no\s+always_on\s+192\.0\.2\.2")
        self.assertRegex(out, r"(?m)^worker-a\s+.*\s1\s+1\s*$")

    def test_status_and_machines_report_the_same_worker_runtime(self):
        self.seed().x("UPDATE machines SET container_runtime='podman' WHERE name='worker-a'")
        _, status, _ = self.run_cli("status")
        _, machines, _ = self.run_cli("machines")
        for out in (status, machines):
            self.assertRegex(out, r"(?m)^worker-a\s+.*\bpodman\b")

    def test_repos_hides_archived_and_flags_public(self):
        self.seed()
        _, out, _ = self.run_cli("repos")
        self.assertRegex(out, r"acct-one/app\s+yes\s+7\s+0\s+yes\s+pool")
        self.assertRegex(out, r"acct-one/site\s+no\s+5\s+0\s+NO")
        self.assertNotIn("acct-one/old", out)

    def test_decisions_truncates_reason(self):
        self.seed()
        _, out, _ = self.run_cli("decisions")
        self.assertIn("R" * 70, out)
        self.assertNotIn("R" * 71, out)
        self.assertRegex(out, r"acct-one/app\s+pool\s+1\s+R")

    def test_stats_formats_percentiles_and_blank_values(self):
        rows = [{"repo": "acct-one/app", "runner": "pool", "jobs": 3, "queue_p50": 30, "queue_p90": None,
                 "run_p50": 600, "run_p90": 7200, "failed": 1}]
        self.on_engine = lambda e: setattr(e, "stats", mock.Mock(return_value=rows))
        _, out, _ = self.run_cli("stats", "--days", "3")
        self.engines[0].stats.assert_called_once_with(3)
        self.assertRegex(out, r"acct-one/app\s+pool\s+3\s+30s\s+10m\s+2\.0h\s+1")

    def test_stats_with_real_engine_and_no_jobs(self):
        _, out, _ = self.run_cli("stats")
        self.assertIn("(none)", out)


class ChangeCommandTests(CLITestCase):
    def test_repo_change_updates_database(self):
        self.seed()
        code, out, _ = self.run_cli("repo", "acct-one/app", "--disable", "--priority", "3", "--max-slots", "4", "--verify-workflow")
        self.assertEqual((code, out.strip()), (0, "ok"))
        r = self.db().one("SELECT * FROM repos WHERE full_name='acct-one/app'")
        self.assertEqual((r["enabled"], r["priority"], r["max_slots"], r["workflow_verified"]), (0, 3, 4, 1))
        self.run_cli("repo", "acct-one/app", "--enable", "--revoke-workflow")
        r = self.db().one("SELECT * FROM repos WHERE full_name='acct-one/app'")
        self.assertEqual((r["enabled"], r["workflow_verified"]), (1, 0))

    def test_repo_change_rejects_public_repo(self):
        self.seed()
        code, out, _ = self.run_cli("repo", "acct-one/site", "--enable")
        self.assertEqual(code, "error: public repos are never allowed on the pool")
        self.assertEqual(out, "")
        self.assertEqual(self.db().one("SELECT enabled FROM repos WHERE full_name='acct-one/site'")["enabled"], 0)

    def test_repo_mutually_exclusive_trust_flags(self):
        self.seed()
        code, _, err = self.run_cli("repo", "acct-one/app", "--verify-workflow", "--revoke-workflow")
        self.assertEqual(code, 2)
        self.assertIn("not allowed with argument", err)

    def test_machine_remove_forgets_a_disabled_idle_worker_only(self):
        db = self.seed()
        db.x("INSERT INTO machine_heartbeats(machine, ts, ok) VALUES('worker-b', 1, 1)")
        db.x("INSERT INTO alerts(ts, kind, key, detail) VALUES(1, 'unidentified-pods', 'worker-b', '1 pod')")
        refusal = "error: Disable the worker and wait for its runners to finish before removing it."
        self.assertEqual(self.run_cli("machine", "worker-a", "--remove")[0], refusal)
        db.x("UPDATE machines SET enabled=0 WHERE name='worker-a'")
        self.assertEqual(self.run_cli("machine", "worker-a", "--remove")[0], refusal, "it still has runners")
        self.assertEqual(self.run_cli("machine", "worker-x", "--remove")[0], "error: unknown machine")
        for change in (("--slots", "0"), ("--allow", ""), ("--enable",)):
            with self.subTest(change=change):
                self.assertEqual(self.run_cli("machine", "worker-b", "--remove", *change)[0],
                                 "Remove a worker separately from other worker changes.")
        self.assertEqual({m["name"] for m in db.q("SELECT name FROM machines")}, {"worker-a", "worker-b"})

        code, out, _ = self.run_cli("machine", "worker-b", "--remove")
        self.assertEqual((code, out), (0, "removed\n"))
        self.assertEqual([m["name"] for m in db.q("SELECT name FROM machines")], ["worker-a"])
        self.assertEqual(db.q("SELECT 1 FROM machine_heartbeats WHERE machine='worker-b'"), [])
        self.assertEqual(db.q("SELECT 1 FROM alerts WHERE key='worker-b' AND resolved_at IS NULL"), [])

        db.x("UPDATE runners SET state='gone' WHERE machine='worker-a'")
        db.x("UPDATE machines SET kind='ssh', node_id='n1' WHERE name='worker-a'")
        code, out, _ = self.run_cli("machine", "worker-a", "--remove")
        self.assertEqual(code, 0)
        self.assertIn("returns as a new, disabled worker", out)
        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM runners")["n"], 2, "runner history stays")

    def test_machine_remove_refuses_a_worker_the_configuration_still_names(self):
        db = self.db()
        self.write_config('[ssh_hosts]\nbox = "box.example"\n')
        db.x("INSERT INTO machines(name, kind, host) VALUES('box','static-ssh','box.example')")
        self.assertIn("[ssh_hosts]", self.run_cli("machine", "box", "--remove")[0])
        self.write_config("")
        self.assertEqual(self.run_cli("machine", "box", "--remove")[0], 0)
        self.assertEqual(db.q("SELECT 1 FROM machines"), [])

        self.seed_live_scope()
        db.x("UPDATE machines SET enabled=0")
        self.assertIn("[readiness]", self.run_cli("machine", "worker-a", "--remove")[0])
        self.assertIsNotNone(db.one("SELECT 1 FROM machines WHERE name='worker-a'"))

    def test_machine_change_updates_database(self):
        self.seed()
        code, out, _ = self.run_cli("machine", "worker-b", "--enable", "--slots", "3", "--class", "opportunistic",
                                    "--ssh-user", "builder", "--labels", "gpu,big")
        self.assertEqual((code, out.strip()), (0, "ok"))
        m = self.db().one("SELECT * FROM machines WHERE name='worker-b'")
        self.assertEqual((m["enabled"], m["slots"], m["class"], m["ssh_user"], m["extra_labels"]),
                         (1, 3, "opportunistic", "builder", "gpu,big"))
        self.run_cli("machine", "worker-b", "--disable")
        self.assertEqual(self.db().one("SELECT enabled FROM machines WHERE name='worker-b'")["enabled"], 0)

    def test_machine_unknown_name_exits_with_error(self):
        code, _, _ = self.run_cli("machine", "worker-missing", "--slots", "1")
        self.assertEqual(code, "error: unknown machine")

    def test_owner_change_updates_database(self):
        self.seed()
        code, _, _ = self.run_cli("owner", "acct-two", "--allowance", "3000", "--reserve", "50", "--hysteresis", "10", "--disable")
        self.assertEqual(code, 0)
        o = self.db().one("SELECT * FROM owners WHERE login='acct-two'")
        self.assertEqual((o["allowance_minutes"], o["reserve_minutes"], o["hysteresis_minutes"], o["enabled"]), (3000, 50, 10, 0))
        self.run_cli("owner", "acct-two", "--enable")
        self.assertEqual(self.db().one("SELECT enabled FROM owners WHERE login='acct-two'")["enabled"], 1)

    def test_owner_out_of_range_rejected(self):
        self.seed()
        code, _, _ = self.run_cli("owner", "acct-two", "--allowance", "-1")
        self.assertEqual(code, "error: allowance_minutes must be 0-1000000")

    def test_mode_dry_writes_setting(self):
        self.db().put("apply", "1")
        code, out, _ = self.run_cli("mode", "dry")
        self.assertEqual((code, out.strip()), (0, "ok"))
        self.assertFalse(self.db().is_live())

    def test_mode_live_requires_confirmation_even_with_a_pinned_runner(self):
        self.seed_live_scope()
        with mock.patch.object(readiness, "report") as probe:
            code, _, errors = self.run_cli("mode", "live")
        self.assertEqual(code, 1)
        self.assertIn(LIVE_PHRASE, errors)
        self.assertFalse(self.db().is_live())
        probe.assert_not_called()

    def test_mode_live_with_scoped_passing_evidence(self):
        self.seed_live_scope()
        with mock.patch.object(readiness, "report", return_value=PASSING):
            code, out, _ = self.run_cli("mode", "live", "--confirm-live", LIVE_PHRASE)
        self.assertEqual((code, out.strip()), (0, "ok"))
        self.assertTrue(self.db().is_live())

    def test_mode_dry_with_unreadable_config_shape(self):
        self.db().put("apply", "1")
        self.write_config("[runner\n")
        code, _, _ = self.run_cli("mode", "dry")
        self.assertEqual(code, 0)
        self.assertFalse(self.db().is_live())

    def test_prioritize_and_undo(self):
        self.on_engine = lambda e: setattr(e, "prioritize", mock.Mock(return_value=None))
        code, out, _ = self.run_cli("prioritize", "101")
        self.assertEqual(code, 0)
        self.engines[0].prioritize.assert_called_once_with(101, True)
        self.assertIn("provisioning prioritized for up to one hour", out)
        _, out, _ = self.run_cli("prioritize", "101", "--undo")
        self.engines[1].prioritize.assert_called_once_with(101, False)
        self.assertIn("priority restored", out)

    def test_prioritize_and_place_a_repository_branch_and_profile(self):
        self.on_engine = lambda e: setattr(e, "set_queue_rule", mock.Mock(return_value=None))
        for argv, call in (
            (("prioritize", "--profile", "acct-one"), mock.call("owner", "acct-one", "", prioritized=True)),
            (("prioritize", "--repo", "acct-one/app", "--undo"), mock.call("repo", "acct-one/app", "", prioritized=False)),
            (("place", "--repo", "acct-one/app", "--branch", "fix", "--only", "w1"),
             mock.call("branch", "acct-one/app", "fix", mode="only", machine="w1")),
            (("place", "101", "--any"), mock.call("job", 101, "", mode="any", machine=None)),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], 0)
                self.assertEqual(self.engines[-1].set_queue_rule.mock_calls, [call])
        for argv in (("prioritize",), ("prioritize", "1", "--profile", "acct-one"), ("prioritize", "--profile", "x", "--branch", "b"),
                     ("prioritize", "--repo", "acct-one/app", "--branch", "")):
            with self.subTest(argv=argv):
                self.assertNotEqual(self.run_cli(*argv)[0], 0)

    def test_prioritize_error_exits(self):
        code, out, _ = self.run_cli("prioritize", "999")
        self.assertIsInstance(code, str)
        self.assertTrue(code)
        self.assertEqual(out, "")


class ConfirmHostedTests(CLITestCase):
    def test_confirm_hosted_success(self):
        self.on_engine = lambda e: setattr(e.router, "confirm_hosted", mock.Mock(return_value=None))
        code, out, _ = self.run_cli("confirm-hosted", "acct-one/app")
        self.assertEqual(code, 0)
        self.engines[0].router.confirm_hosted.assert_called_once_with("acct-one/app")
        self.assertEqual(out.strip(), "Hosted recovery confirmed.")

    def test_confirm_hosted_error_exits_with_message(self):
        self.on_engine = lambda e: setattr(e.router, "confirm_hosted", mock.Mock(return_value="not hosted yet"))
        code, out, _ = self.run_cli("confirm-hosted", "acct-one/app")
        self.assertEqual(code, "not hosted yet")
        self.assertEqual(out, "")


class RouterDiscoverTests(CLITestCase):
    ROWS = [{"repo": "acct-one/app", "target": "pool", "used": 10.6, "reserve": 200.2, "remaining": None,
             "applied": False, "reason": "x" * 100}]

    def _mock_router(self, rows=None):
        self.on_engine = lambda e: setattr(e.router, "run", mock.Mock(return_value=rows or self.ROWS))

    def test_router_dry_run_prints_table_and_note(self):
        self._mock_router()
        code, out, _ = self.run_cli("router", "--owner", "acct-one", "--repo", "acct-one/app")
        self.assertEqual(code, 0)
        call = self.engines[0].router.run.call_args
        self.assertEqual(call.kwargs["apply"], False)
        self.assertEqual((call.kwargs["owner_filter"], call.kwargs["repo_filter"]), ("acct-one", "acct-one/app"))
        self.assertRegex(out, r"acct-one/app\s+pool\s+11\s+200\s+unknown\s+no\s+x{80}\s*$|acct-one/app\s+pool\s+11\s+200\s+unknown\s+no\s+x{80}")
        self.assertNotIn("x" * 81, out)
        self.assertIn("(dry run: no CI_RUNNER variable was written", out)

    def test_router_apply_requires_live_mode(self):
        self.write_config(GOOD_RUNNER)
        self._mock_router()
        code, _, _ = self.run_cli("router", "--apply")
        self.assertEqual(code, "enable live mode before applying routing")
        self.engines[0].router.run.assert_not_called()

    def test_router_apply_requires_verified_runner(self):
        self._mock_router()
        with self.assertRaises(ValueError):
            self.run_cli("router", "--apply")

    def test_router_apply_when_live(self):
        self.approve_live()
        rows = [dict(self.ROWS[0], applied=True, remaining=33.3)]
        self._mock_router(rows)
        code, out, _ = self.run_cli("router", "--apply")
        self.assertEqual(code, 0)
        self.assertTrue(self.engines[-1].router.run.call_args.kwargs["apply"])
        self.assertRegex(out, r"pool\s+11\s+200\s+33\s+yes")
        self.assertNotIn("dry run", out)

    def test_discover_refreshes_then_lists_machines(self):
        self.seed()
        self.on_engine = lambda e: setattr(e, "discover", mock.Mock())
        code, out, _ = self.run_cli("discover")
        self.assertEqual(code, 0)
        self.engines[0].discover.assert_called_once_with()
        self.assertIn("accounts, repositories and tailnet machines refreshed", out)
        self.assertIn("worker-a", out)


class WatchTests(CLITestCase):
    def test_watch_clears_renders_and_stops_on_interrupt(self):
        self.seed()

        class Terminal(io.StringIO):
            def isatty(self):
                return True

        with mock.patch.dict(os.environ, TERM="xterm"), \
                mock.patch.object(io, "StringIO", Terminal), \
                mock.patch.object(cli.time, "sleep", side_effect=[None, KeyboardInterrupt]) as sleep:
            code, out, _ = self.run_cli("watch", "--every", "7")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("\033[2J\033[H"), 2)
        self.assertEqual(sleep.call_args_list, [mock.call(7), mock.call(7)])
        self.assertEqual(out.count("queue: 1 queued, 1 running"), 2)
        self.assertEqual(out.count("id   pri"), 2)

    def test_watch_redirected_output_is_plain_text(self):
        self.seed()
        with mock.patch.dict(os.environ, TERM="xterm"), \
                mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt):
            code, out, _ = self.run_cli("watch")
        self.assertEqual(code, 0)
        self.assertIn("queue: 1 queued, 1 running", out)
        self.assertNotIn("\033", out)


class AppAuthTests(CLITestCase):
    def test_app_create_runs_manifest_flow(self):
        with mock.patch.object(cli, "run_manifest_flow", return_value="example-app") as flow:
            code, out, _ = self.run_cli("app", "create", "--org", "example-org", "--app-name", "pool", "--port", "9999", "--no-browser")
        self.assertEqual(code, 0)
        flow.assert_called_once_with("pool", "example-org", 9999, False, visibility="private")
        self.assertIn("created GitHub App 'example-app'", out)

    def test_app_falls_back_to_default_app_auth_when_tokens_have_none(self):
        self.gh = FakeGH(app=None)
        with mock.patch.object(cli, "AppAuth", return_value=FakeApp(configured=False)) as ctor:
            code, _, _ = self.run_cli("app", "install")
        ctor.assert_called_once_with()
        self.assertEqual(code, "no GitHub App configured yet: run `cipool app create`")

    def test_app_install_prints_link(self):
        _, out, _ = self.run_cli("app", "install")
        self.assertIn("https://github.com/apps/example-app/installations/new", out)

    def test_app_status_lists_installations(self):
        self.gh = FakeGH(FakeApp(installs=[{"account": "acct-one", "id": 7, "repository_selection": "selected", "suspended": False}]))
        _, out, _ = self.run_cli("app", "status")
        self.assertIn("app: example-app (id 42)", out)
        self.assertRegex(out, r"acct-one\s+7\s+selected\s+False")

    def test_app_status_reports_listing_failure(self):
        self.gh = FakeGH(FakeApp(fail=RuntimeError("HTTP 500")))
        code, out, _ = self.run_cli("app", "status")
        self.assertEqual(code, 0)
        self.assertIn("could not list installations: HTTP 500", out)

    def test_auth_login_requires_owner(self):
        code, _, _ = self.run_cli("auth", "login")
        self.assertEqual(code, "usage: cipool auth login OWNER")

    def test_auth_login_requires_configured_app(self):
        self.gh = FakeGH(FakeApp(configured=False))
        code, _, _ = self.run_cli("auth", "login", "acct-one")
        self.assertEqual(code, "no GitHub App configured yet: run `cipool app create`")

    def test_auth_login_runs_device_flow(self):
        app = FakeApp()
        self.gh = FakeGH(app)
        code, out, _ = self.run_cli("auth", "login", "acct-one")
        self.assertEqual(code, 0)
        self.assertIn("Open https://github.example/login/device signed in as 'acct-one'", out)
        self.assertIn("ABCD-1234", out)
        self.assertIn("signed in as acct-one", out)
        self.assertEqual(app.polled, [("ABCD-1234", "acct-one")])

    def test_auth_login_refuses_an_organization(self):
        app = FakeApp()
        self.gh = FakeGH(app)
        self.db().x("INSERT INTO owners(login, account_type) VALUES('example-org', 'organization')")
        code, _, _ = self.run_cli("auth", "login", "Example-Org")
        self.assertIn("is an organization: it does not sign in", code)
        self.assertEqual(app.polled, [])

    def test_status_shows_organization_type_and_billing_note(self):
        self.db().x("""INSERT INTO owners(login, account_type, billing_note)
                       VALUES('example-org', 'organization', 'organization billing unreadable (HTTP 403)')""")
        _, out, _ = self.run_cli("status")
        self.assertRegex(out, r"example-org\s+organization\s+\?")
        self.assertIn("example-org: organization billing unreadable (HTTP 403)", out)

    def test_auth_status_lists_token_kinds(self):
        self.seed()
        _, out, _ = self.run_cli("auth", "status")
        lines = out.splitlines()
        self.assertEqual([l.split()[0] for l in lines], ["acct-off", "acct-one", "acct-two"])
        self.assertRegex(lines[1], r"repo token: app\s+billing token: pat")

    def test_auth_check_reports_status_codes_without_tokens(self):
        self.seed()
        self.gh.billing_fail = {"acct-two": HTTPStatusError(403), "acct-off": RuntimeError("down")}
        _, out, _ = self.run_cli("auth", "check")
        self.assertRegex(out, r"acct-off\s+401\s+0\s+app\s+pat")
        self.assertRegex(out, r"acct-one\s+200\s+200\s+app\s+pat")
        self.assertRegex(out, r"acct-two\s+401\s+403\s+app\s+pat")
        self.assertIn("No token value is ever printed", out)
        now = time.gmtime()
        self.assertIn(("acct-one", now.tm_year, now.tm_mon), self.gh.billing_calls)


class AccessTests(CLITestCase):
    def setUp(self):
        super().setUp()
        self.write_config('main_account = "acct-main"\n')
        self.grant = ["--grant", "acct-two/app=write"]
        self.preview = cli.acc.Preview("acct-main", 30, (
            cli.acc.Grant("acct-two/app", "write", 5, "acct-two", 10, "User"),
        ))

    def test_access_requires_main_account(self):
        self.write_config("")
        code, _, _ = self.run_cli("access", "list")
        self.assertIn("main_account", code)

    def test_access_lists_candidates(self):
        with mock.patch.object(cli.acc, "candidates", return_value={
            "recipient": "acct-main", "repositories": [
                {"repo": "acct-org/app", "github_id": 11, "roles": ["read", "write"]},
                {"repo": "acct-two/app", "github_id": 12, "roles": ["write"]},
            ],
        }):
            code, out, _ = self.run_cli("access", "list")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^acct-org/app\s+read, write\s*$")
        self.assertRegex(out, r"(?m)^acct-two/app\s+write\s*$")

    def test_access_list_reports_unavailable_inventory(self):
        with mock.patch.object(cli.acc, "candidates", side_effect=sqlite3.OperationalError("disk I/O error")):
            code, out, err = self.run_cli("access", "list")
        self.assertEqual(code, "Repository inventory is unavailable.")
        self.assertEqual((out, err), ("", ""))
        with mock.patch.object(cli.acc, "candidates", return_value={"recipient": "acct-main", "repositories": []}):
            code, out, _ = self.run_cli("access", "list")
        self.assertEqual(code, 0)
        self.assertIn("Eligible repositories for acct-main:", out)

    def test_access_plan_is_read_only(self):
        with mock.patch.object(cli.acc, "preview", return_value=self.preview) as preview, \
                mock.patch.object(cli.acc, "apply") as apply:
            code, out, _ = self.run_cli("access", "plan", *self.grant)
        self.assertEqual(code, 0)
        e = self.engines[0]
        preview.assert_called_once_with(e.gh, e.db, "acct-main", [{"repo": "acct-two/app", "role": "write"}])
        self.assertRegex(out, r"acct-two/app\s+write")
        apply.assert_not_called()

    def confirm_after_preview(self, confirmation, expected=()):
        """An input() stand-in that fails unless the recipient, repository and role were printed before the prompt."""
        def ask(prompt=""):
            shown = sys.stdout.getvalue()
            self.assertIn("acct-main", shown)
            self.assertRegex(shown, r"acct-two/app\s+write")
            for text in expected:
                self.assertIn(text, shown)
            if isinstance(confirmation, BaseException):
                raise confirmation
            return confirmation
        return ask

    def test_access_apply_requires_confirmation_after_showing_plan(self):
        for confirmation in ("", "no", KeyboardInterrupt()):
            with self.subTest(confirmation=confirmation), mock.patch.object(cli.acc, "preview", return_value=self.preview), \
                    mock.patch.object(cli.acc, "apply") as apply, \
                    mock.patch("builtins.input", side_effect=self.confirm_after_preview(confirmation)) as ui:
                code, out, err = self.run_cli("access", "apply", *self.grant)
                ui.assert_called_once()
                self.assertEqual(code, 0)
                self.assertRegex(out, r"acct-two/app\s+write")
                self.assertIn("Canceled. No invitations sent.", out)
                self.assertNotIn("may already have been made", out)
                self.assertEqual(err, "")
                apply.assert_not_called()

    def test_access_apply_interrupted_while_sending_warns_to_check_github(self):
        with mock.patch.object(cli.acc, "preview", return_value=self.preview), \
                mock.patch.object(cli.acc, "apply", side_effect=KeyboardInterrupt) as apply, \
                mock.patch("builtins.input", return_value="INVITE"):
            code, out, _ = self.run_cli("access", "apply", *self.grant)
        apply.assert_called_once()
        self.assertIsInstance(code, str)  # SystemExit with a message exits with status 1
        self.assertIn("may already have been made", code)
        self.assertIn("pending invitations and access in GitHub before retrying", code)
        self.assertNotIn("Canceled", out)

    def test_access_apply_exits_on_unreadable_confirmation(self):
        message = "Could not read confirmation. No invitations sent."
        for error in (EOFError(), OSError("stdin unavailable"),
                      RuntimeError("input(): lost sys.stdin"), ValueError("stdin closed")):
            with self.subTest(error=error), mock.patch.object(cli.acc, "preview", return_value=self.preview), \
                    mock.patch.object(cli.acc, "apply") as apply, mock.patch("builtins.input", side_effect=error):
                code, out, err = self.run_cli("access", "apply", *self.grant)
                # run_cli catches SystemExit before Python can print its string to stderr and exit with status 1.
                self.assertEqual(code, message)
                self.assertRegex(out, r"acct-two/app\s+write")
                self.assertNotIn(message, out)
                self.assertEqual(err, "")
                apply.assert_not_called()

    def test_access_apply_passes_the_displayed_preview(self):
        results = [{"repo": "acct-two/app", "role": "write", "outcome": "invited", "invitation": 5}]
        with mock.patch.object(cli.acc, "preview", return_value=self.preview), \
                mock.patch.object(cli.acc, "apply", return_value=results) as apply, \
                mock.patch("builtins.input", side_effect=self.confirm_after_preview("INVITE")) as ui:
            code, out, _ = self.run_cli("access", "apply", *self.grant)
        self.assertEqual(code, 0)
        ui.assert_called_once()
        e = self.engines[0]
        apply.assert_called_once_with(e.gh, e.db, "acct-main", self.preview)
        self.assertRegex(out, r"acct-two/app\s+write\s+invited\s+5")

    def test_access_apply_reports_partial_failure_and_scope_drift(self):
        with mock.patch.object(cli.acc, "preview", return_value=self.preview), \
                mock.patch.object(cli.acc, "apply") as apply, mock.patch("builtins.input", return_value="INVITE"):
            apply.return_value = [{"repo": "acct-two/app", "role": "write", "outcome": "failed", "detail": "HTTP 403"}]
            code, out, _ = self.run_cli("access", "apply", *self.grant)
            self.assertIn("Some invitations were not confirmed", code)
            self.assertIn("HTTP 403", out)
            apply.side_effect = cli.acc.ScopeChanged("No invitations sent.")
            code, _, _ = self.run_cli("access", "apply", *self.grant)
            self.assertEqual(code, "No invitations sent.")

    def test_access_apply_reports_direct_grants_as_success(self):
        results = [{"repo": "acct-two/app", "role": "write", "outcome": "granted"}]
        with mock.patch.object(cli.acc, "preview", return_value=self.preview), \
                mock.patch.object(cli.acc, "apply", return_value=results), \
                mock.patch("builtins.input", side_effect=self.confirm_after_preview(
                    "INVITE", ("GitHub grants access immediately, without an invitation to accept",))):
            code, out, _ = self.run_cli("access", "apply", *self.grant)
        self.assertEqual(code, 0)
        self.assertIn("Enterprise Managed User", out.split("acct-two/app")[1])  # shown before the confirmation
        self.assertRegex(out, r"acct-two/app\s+write\s+granted")
        self.assertIn("granted: GitHub reports the approved access; there is no invitation to accept.", out)
        self.assertNotIn("must accept", out)

    def test_old_bulk_commands_are_rejected(self):
        for args in (("apply", "--yes"), ("accept",), ("verify",)):
            with self.subTest(args=args):
                code, _, _ = self.run_cli("access", *args)
                self.assertEqual(code, 2)


class AccessIntegrationTests(CLITestCase):
    """The real access.preview/apply and GitHub client behind the CLI; only GitHub's REST API is simulated."""

    def setUp(self):
        super().setUp()
        from cipool.github import GH
        from test_access_paths import InvitationGitHub, READ, RECIPIENT, WRITE
        from test_cipool import FakeTokens as RepoTokens

        self.write_config(f'main_account = "{RECIPIENT}"\n')
        db = self.db()
        for owner in ("alice", "bob"):
            db.x("INSERT INTO owners(login, enabled) VALUES(?,1)", (owner,))
        self.github = InvitationGitHub(db)
        self.gh = GH(RepoTokens(), transport=self.github)
        self.grants = ["--grant", f"{READ['repo']}=read", "--grant", f"{WRITE['repo']}=write"]
        self.read, self.write = READ["repo"], WRITE["repo"]

    def test_plan_accepts_repo_and_role_without_github_id(self):
        code, out, _ = self.run_cli("access", "plan", *self.grants)
        self.assertEqual(code, 0, out)
        self.assertRegex(out, rf"{self.read}\s+read")
        self.assertRegex(out, rf"{self.write}\s+write")
        self.assertEqual(self.github.writes, [])

    def test_apply_sends_the_reviewed_invitations(self):
        with mock.patch("builtins.input", return_value="INVITE"):
            code, out, _ = self.run_cli("access", "apply", *self.grants)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.github.writes, [(self.read, {"permission": "pull"}), (self.write, None)])
        self.assertRegex(out, rf"{self.read}\s+read\s+invited\s+1")
        self.assertIn("must accept the invitation", out)

    def test_unknown_repository_is_refused_before_any_request(self):
        code, _, _ = self.run_cli("access", "plan", "--grant", "alice/unknown=write")
        self.assertIn("no longer an eligible admitted repository", code)
        self.assertEqual(self.github.calls, [])
        self.assertEqual(self.github.writes, [])


class WorkflowTests(CLITestCase):
    TEXT = "jobs:\n  build:\n    runs-on: ubuntu-latest\n  mac:\n    runs-on: macos-14\n"

    def wf(self, text=None):
        path = os.path.join(self.tmp.name, "ci.yml")
        with open(path, "w") as f:
            f.write(self.TEXT if text is None else text)
        return path

    def read(self, path):
        with open(path) as f:
            return f.read()

    def test_lint_classifies_lines(self):
        _, out, _ = self.run_cli("workflow", "lint", self.wf())
        self.assertRegex(out, r"3\s+hosted-linux\s+runs-on: ubuntu-latest")
        self.assertRegex(out, r"5\s+other\s+runs-on: macos-14")
        self.assertIn("routed = reads CI_RUNNER", out)

    def test_patch_previews_without_writing(self):
        path = self.wf()
        _, out, _ = self.run_cli("workflow", "patch", path)
        self.assertIn("--- a/ci.yml", out)
        self.assertIn("-    runs-on: ubuntu-latest", out)
        self.assertIn("CI_RUNNER", out)
        self.assertIn("(preview only: add --write to modify the file)", out)
        self.assertEqual(self.read(path), self.TEXT)

    def test_patch_write_modifies_file(self):
        path = self.wf()
        _, out, _ = self.run_cli("workflow", "patch", path, "--write")
        self.assertIn("updated lines [3]", out)
        new = self.read(path)
        self.assertIn("CI_RUNNER", new)
        self.assertNotIn("runs-on: ubuntu-latest", new)
        self.assertIn("runs-on: macos-14", new)

    def test_patch_nothing_to_change(self):
        path = self.wf("jobs:\n  mac:\n    runs-on: macos-14\n")
        _, out, _ = self.run_cli("workflow", "patch", path, "--write")
        self.assertEqual(out.strip(), "nothing to change")


class MaintainTests(CLITestCase):
    ROWS = [{"machine": "worker-a", "disk": "40% used", "docker": "3 images", "actions": ["pulled image", "pruned 2GB"]}]

    def test_retire_runner_forwards_confirmation(self):
        phrase = "DAEMON DESTROYED box RETIRE cipool-test"
        with mock.patch.object(Engine, "retire_runner", return_value=None) as retire:
            _, out, _ = self.run_cli("retire-runner", "cipool-test", "--worker", "box", "--confirm", phrase)
        retire.assert_called_once_with("cipool-test", "box", phrase)
        self.assertIn("retired local reservation", out)

    def test_maintain_report_only(self):
        with mock.patch.object(cli.maint, "maintain", return_value=self.ROWS) as m:
            _, out, _ = self.run_cli("maintain", "--machine", "worker-a")
        e = self.engines[0]
        m.assert_called_once_with(e.db, e.cfg, e.run, False, "worker-a")
        self.assertIn("worker-a\n  disk:   40% used\n  docker: 3 images\n  - pulled image\n  - pruned 2GB", out)
        self.assertIn("(report only: add --apply", out)

    def test_maintain_apply(self):
        with mock.patch.object(cli.maint, "maintain", return_value=[]) as m:
            _, out, _ = self.run_cli("maintain", "--apply")
        self.assertEqual(m.call_args.args[3:], (True, None))
        self.assertNotIn("report only", out)


class FleetHubTests(CLITestCase):
    def test_preview_counts_without_sending(self):
        with mock.patch.object(cli.observations, "publish", return_value=([None, None], 1)) as pub:
            code, out, _ = self.run_cli("fleethub")
        self.assertEqual(code, 0)
        self.assertIsNone(pub.call_args.kwargs["key"])
        self.assertEqual(pub.call_args.args[3], 45)
        self.assertEqual(out.strip(), "preview: 2 fresh observations, 1 skipped")

    def test_preview_requires_valid_url(self):
        code, out, _ = self.run_cli("fleethub")
        self.assertRegex(code, "FleetHub URL must use HTTPS")
        self.assertEqual(out, "")

    def test_preview_with_real_publish_skips_stale_machine(self):
        self.seed()
        self.write_config(HUB)
        _, out, _ = self.run_cli("fleethub")
        self.assertEqual(out.strip(), "preview: 0 fresh observations, 1 skipped")

    def test_apply_uses_env_key_and_succeeds(self):
        with mock.patch.dict(os.environ, {"FLEETHUB_OBSERVATION_KEY": "synthetic-key"}), \
                mock.patch.object(cli.observations, "publish", return_value=([200, 201], 0)) as pub:
            code, out, _ = self.run_cli("fleethub", "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(pub.call_args.kwargs["key"], "synthetic-key")
        self.assertEqual(out.strip(), "FleetHub: HTTP 200, HTTP 201. Skipped: 0.")

    def test_apply_failure_exits_nonzero(self):
        with mock.patch.object(cli.observations, "publish", return_value=([500, 0], 2)):
            code, out, _ = self.run_cli("fleethub", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("FleetHub: HTTP 500, connection failed. Skipped: 2.", out)

    def test_apply_nothing_sent(self):
        with mock.patch.object(cli.observations, "publish", return_value=([], 0)):
            code, out, _ = self.run_cli("fleethub", "--apply")
        self.assertEqual(code, 0)
        self.assertIn("FleetHub: none sent. Skipped: 0.", out)

    def test_apply_without_key_exits_with_message(self):
        env = {k: v for k, v in os.environ.items() if k != "FLEETHUB_OBSERVATION_KEY"}
        self.seed()
        self.write_config(HUB)
        with mock.patch.dict(os.environ, env, clear=True):
            code, _, _ = self.run_cli("fleethub", "--apply")
        self.assertEqual(code, "configure a valid FleetHub observation credential")


class ServeTests(CLITestCase):
    def _serve(self, *args, srv_effect=KeyboardInterrupt):
        srv = mock.Mock()
        srv.serve_forever.side_effect = srv_effect
        before = signal.getsignal(signal.SIGTERM)
        seen = {}

        def start():
            seen["handler"] = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(cli, "serve", return_value=srv) as serve, mock.patch.object(cli, "Service") as svc:
            svc.return_value.start.side_effect = start
            svc.return_value.stop.return_value = []
            result = self.run_cli("serve", *args)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        return result, serve, svc, srv, seen

    def test_serve_dry_run_on_loopback(self):
        (code, out, _), serve, svc, srv, seen = self._serve("--port", "9001")
        self.assertEqual(code, 0)
        serve.assert_called_once_with(self.engines[0], "127.0.0.1", 9001)
        svc.assert_called_once_with(self.engines[0])
        svc.return_value.stop.assert_called_once_with()
        srv.server_close.assert_called_once_with()
        self.assertIn("cipool dry-run · dashboard http://127.0.0.1:9001", out)
        self.assertFalse(self.db().is_live())
        with self.assertRaises(KeyboardInterrupt):
            seen["handler"](signal.SIGTERM, None)

    def test_serve_reports_loops_cut_off_by_the_grace_period(self):
        srv = mock.Mock()
        srv.serve_forever.side_effect = KeyboardInterrupt
        with mock.patch.object(cli, "serve", return_value=srv), mock.patch.object(cli, "Service") as svc:
            svc.return_value.stop.return_value = ["router"]
            code, _, err = self.run_cli("serve")
        self.assertEqual(code, 0)
        self.assertIn("cipool: stopped before router finished; its unsent writes were not sent", err)
        srv.server_close.assert_called_once_with()

    def test_second_stop_signal_ends_the_drain_and_still_cleans_up(self):
        srv = mock.Mock()
        srv.serve_forever.side_effect = KeyboardInterrupt
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(cli, "serve", return_value=srv), mock.patch.object(cli, "Service") as svc:
            svc.return_value.stop.side_effect = KeyboardInterrupt
            code, _, err = self.run_cli("serve")
        self.assertEqual(code, 0)
        self.assertIn("stop signal repeated; exiting without waiting", err)
        srv.server_close.assert_called_once_with()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_serve_live_requires_confirmation(self):
        self.seed_live_scope()
        (code, out, errors), *_ = self._serve("--live")
        self.assertEqual(code, 0)
        self.assertFalse(self.db().is_live())
        self.assertIn(LIVE_PHRASE, errors)
        self.assertIn("continuing in dry run", errors)
        self.assertIn("cipool dry-run", out)

    def test_serve_saved_live_without_approval_falls_back_to_dry(self):
        db = self.seed_live_scope()
        db.put("apply", "1")
        with mock.patch.object(readiness, "report", return_value=PASSING):
            (code, out, errors), *_ = self._serve()
        self.assertEqual(code, 0)
        self.assertFalse(db.is_live())
        self.assertIn("Saved approval is missing", errors)
        self.assertIn("cipool dry-run", out)

    def test_serve_live_enables_mode_with_confirmation_and_readiness(self):
        self.seed_live_scope()
        with mock.patch.object(readiness, "report", return_value=PASSING):
            (code, out, _), *_ = self._serve("--live", "--confirm-live", LIVE_PHRASE, "--bind", "127.0.0.2")
        self.assertEqual(code, 0)
        self.assertTrue(self.db().is_live())
        self.assertIn("cipool LIVE · dashboard http://127.0.0.2:8787", out)

    def test_serve_dry_discards_saved_approval_without_probing(self):
        self.approve_live()
        with mock.patch.object(readiness, "report") as probe:
            (code, out, _), *_ = self._serve("--dry")
        probe.assert_not_called()
        self.assertEqual(code, 0)
        self.assertFalse(self.db().is_live())
        self.assertIn("cipool dry-run", out)

    def test_serve_rejects_non_loopback_bind(self):
        with mock.patch.object(cli, "serve") as serve:
            code, _, _ = self.run_cli("serve", "--bind", "0.0.0.0")
        self.assertEqual(code, "dashboard requires an IPv4 loopback address")
        serve.assert_not_called()

    def test_serve_cleans_up_on_unexpected_error(self):
        srv = mock.Mock()
        srv.serve_forever.side_effect = RuntimeError("socket died")
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(cli, "serve", return_value=srv), mock.patch.object(cli, "Service") as svc:
            svc.return_value.stop.return_value = []
            with self.assertRaisesRegex(RuntimeError, "socket died"):
                self.run_cli("serve")
        svc.return_value.stop.assert_called_once_with()
        srv.server_close.assert_called_once_with()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)


class EntryPointTests(CLITestCase):
    def test_subcommand_is_required(self):
        code, _, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("the following arguments are required: cmd", err)

    def test_main_uses_real_engine_with_config_file(self):
        self.write_config('main_account = "acct-main"\nloop_interval_s = 20\n')
        seen = {}
        real = cli.Engine

        def capture(db, cfg):
            seen["cfg"] = cfg
            return real(db, gh=self.gh, cfg=cfg)
        with mock.patch.object(cli, "Engine", side_effect=capture), contextlib.redirect_stdout(io.StringIO()):
            cli.main(["--db", self.db_path, "--config", self.cfg_path, "status"])
        self.assertEqual((seen["cfg"]["main_account"], seen["cfg"]["loop_interval_s"]), ("acct-main", 20))

    def test_package_main_invokes_cli_main(self):
        with mock.patch.object(cli, "main", return_value=7) as m, mock.patch.object(sys, "argv", ["cipool", "status"]):
            sys.modules.pop("cipool.__main__", None)
            with self.assertRaises(SystemExit) as exit_status:
                runpy.run_module("cipool", run_name="__main__")
        m.assert_called_once_with(["status"])
        self.assertEqual(exit_status.exception.code, 7)

    def test_cli_module_runs_as_script(self):
        argv = ["cipool", "--db", self.db_path, "--config", self.cfg_path, "mode", "dry"]
        self.db().put("apply", "1")
        env = {"HOME": self.tmp.name, "CIPOOL_HOME": self.tmp.name}
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(out), mock.patch("cipool.engine.make_tokens", return_value=FakeTokens()):
            sys.modules.pop("cipool.cli.__main__", None)
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                runpy.run_module("cipool.cli", run_name="__main__")
        self.assertEqual(out.getvalue().strip(), "ok")
        self.assertFalse(self.db().is_live())


if __name__ == "__main__":
    unittest.main()
