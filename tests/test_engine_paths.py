"""Engine path coverage. SIMULATED: fake GitHub transport, fake shell, fixed clock. No network."""
import contextlib, gc, io, json, os, shlex, shutil, sqlite3, subprocess, sys, tempfile, threading, time, unittest, warnings
from types import SimpleNamespace
from unittest import mock

from test_cipool import NOW, FakeShell, add_machine, add_repo, make_engine, queue_job
from test_machines_paths import _end_tracked_client
from cipool import engine, machine_history
from cipool.db import DB
from cipool.engine import Engine, Service, load_config, percentile
from cipool.github import GHError
from cipool.machines import sync_machines

LINUX_SAMPLE = "linux 8\n0.5 0.5 0.5 1/1 1\nMemTotal: 16777216\nMemAvailable: 8388608\n"


class ScriptShell(FakeShell):
    """FakeShell with switchable docker ping/list/capacity results."""
    def __init__(self):
        super().__init__()
        self.ping_fail = self.list_fail = self.capacity_raise = False
        self.sample = ""

    def __call__(self, cmd, input=None, timeout=60):
        text = " ".join(cmd)
        if "docker info" in text and self.ping_fail:
            self.cmds.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="down")
        if "docker ps" in text and self.list_fail:
            self.cmds.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if "uname -s" in text:
            self.cmds.append(cmd)
            if self.capacity_raise:
                raise TimeoutError
            return SimpleNamespace(returncode=0, stdout=self.sample, stderr="")
        return super().__call__(cmd, input, timeout)


def engine_with(shell=None, live=True, **cfg):
    e, db, g, sh = make_engine(live=live)
    if shell is not None:
        e.run = sh = shell
    e.cfg.update(cfg)
    return e, db, g, sh


def docker_runs(sh):
    return [c for c in sh.cmds if "docker run" in " ".join(c)]


def end_client_on_cleanup(test, name):
    """Register, before the client exists, a cleanup that ends every attached launch client for `name` through the
    checked tracked-client cleanup: it reaps the client (bounded), waits for its monitor to release the pending mark,
    and fails, keeping the tracking, if the monitor does not finish."""
    from cipool import machines

    def end():
        for process in list(machines._LAUNCH_CLIENTS.get(name, ())):
            _end_tracked_client(name, process)
    test.addCleanup(end)


class DetachedBackend:
    """A backend whose client exits at once (success) while the remote launch may still be running."""
    def __init__(self):
        self.starts = []

    def start(self, name, _repo, _jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
        self.starts.append(name)


class FinishedJobReleasesItsSlot(unittest.TestCase):
    """SIMULATED: a one-job runner whose job GitHub reports completed has no launch left to wait for. Its slot is
    released once its container is confirmed gone, not at the end of the launch window. Moving clock, whole ticks."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=1)
        self.e._sync_inventory = lambda: None  # tailnet discovery would mark the fixture worker offline
        queue_job(self.g, "alice/app", 1)
        self.tick(0)
        self.name = self.runner()["name"]
        self.assertIn(self.name, self.sh.containers)

    def tick(self, seconds):
        self.e.now = lambda: NOW + seconds
        self.e.tick()

    def runner(self):
        return self.db.one("SELECT * FROM runners ORDER BY spawned_at, rowid LIMIT 1")

    def online(self, busy=True):
        self.g.runners_["alice/app"] = [{"id": 101, "name": self.name, "status": "online", "busy": busy}]

    def job(self, status, runner=None, job_id=1):
        stamp = lambda s: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + s))
        self.g.jobs_[job_id][0].update(status=status, runner_name=runner or self.name, started_at=stamp(5))
        if status == "completed":
            self.g.jobs_[job_id][0].update(conclusion="success", completed_at=stamp(31))
        next(r for r in self.g.runs_["alice/app"] if r["id"] == job_id)["status"] = status

    def finish(self, container_gone=True):
        """The job completes; GitHub drops the one-job runner and its container exits."""
        self.job("completed")
        self.g.runners_["alice/app"] = []
        if container_gone:
            self.sh.containers.discard(self.name)

    def test_slot_is_released_and_reused_in_the_tick_that_sees_the_job_completed(self):
        self.online()
        self.job("in_progress")
        self.tick(15)
        self.assertEqual(self.runner()["state"], "busy")
        self.finish()
        queue_job(self.g, "alice/app", 2)
        self.tick(35)
        self.assertEqual((self.runner()["state"], self.runner()["ended_at"]), ("gone", NOW + 35))
        self.assertEqual(self.e.last_plan[0]["action"], "spawn", "the waiting job takes the freed slot")

    def test_slot_is_released_when_the_runner_was_never_seen_online(self):
        self.finish()
        self.tick(35)
        self.assertEqual((self.runner()["state"], self.runner()["ended_at"]), ("gone", NOW + 35))

    def test_slot_is_held_while_the_container_exists(self):
        for seen in (False, True):
            with self.subTest(seen=seen):
                self.setUp()
                if seen:
                    self.online()
                    self.job("in_progress")
                    self.tick(15)
                self.finish(container_gone=False)
                self.tick(35)
                self.assertNotEqual(self.runner()["state"], "gone")
                self.sh.containers.discard(self.name)
                self.tick(50)
                self.assertEqual(self.runner()["state"], "gone")

    def test_slot_is_held_while_the_runtime_cannot_be_read(self):
        self.finish()
        with mock.patch("cipool.machines.LocalExecutor.list", side_effect=RuntimeError("unreadable")):
            self.tick(35)
        self.assertNotEqual(self.runner()["state"], "gone")

    def test_slot_is_held_while_the_launch_client_is_attached(self):
        from cipool import machines
        self.finish()
        with mock.patch.dict(machines._PENDING_LAUNCHES, {self.name: 1}):
            self.tick(35)
            self.assertNotEqual(self.runner()["state"], "gone")
        self.tick(50)
        self.assertEqual(self.runner()["state"], "gone")

    def test_launch_window_still_holds_a_runner_without_a_completed_job(self):
        """Absent container, but no proof that the launch is over: unassigned, still running, or another runner's job."""
        def unassigned():
            pass

        def running():
            self.job("in_progress")

        def other_runner():
            self.job("completed", runner="cipool-m1-other")
        for case in (unassigned, running, other_runner):
            for seen in (False, True):
                with self.subTest(case=case.__name__, seen=seen):
                    self.setUp()
                    if seen:
                        self.online(busy=False)
                        self.tick(15)
                        self.g.runners_["alice/app"] = []
                    case()
                    self.sh.containers.discard(self.name)
                    self.tick(35)
                    self.tick(230)
                    self.assertNotEqual(self.runner()["state"], "gone")
                    self.tick(260)
                    self.assertEqual(self.runner()["state"], "gone")

    def test_a_completed_job_of_the_same_runner_name_in_another_repository_does_not_count(self):
        self.db.x("""INSERT INTO jobs(id,run_id,repo,status,runner_name,labels) VALUES(9,9,'bob/site','completed',?,'[]')""",
                  (self.name,))
        self.sh.containers.discard(self.name)
        self.tick(35)
        self.assertNotEqual(self.runner()["state"], "gone")


class UnblockAfterCompletedJob(unittest.TestCase):
    """SIMULATED: `cipool unblock` ten seconds after a launch, so inside its 240-second window. A second engine on the
    same database stands in for the CLI. Launch clients are real local `sleep` processes."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        self.addCleanup(self.db.close)
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=1)
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        with mock.patch("cipool.engine.executor_for", return_value=DetachedBackend()):
            self.e.dispatch(apply=True)
        self.name = self.db.one("SELECT name FROM runners")["name"]
        self.sh.containers.add(self.name)
        self.e.now = lambda: NOW + 10
        self.cli = Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW + 10)
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"], NOW + 240)

    def job(self, status, repo="alice/app"):
        self.db.x("""INSERT OR REPLACE INTO jobs(id,run_id,repo,status,runner_name,labels)
                     VALUES(1,1,?,?,?,'[]')""", (repo, status, self.name))

    def state(self):
        return self.db.one("SELECT state FROM runners")["state"]

    def foreign_client(self):
        """A running client recorded by another process: this one has no pending mark for it."""
        from cipool.machines import process_start
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.db.x("UPDATE runners SET launch_client_pid=?, launch_client_start=?",
                  (process.pid, process_start(process.pid)))
        return process

    def assert_untouched(self, cmds_before):
        self.assertEqual(self.sh.cmds[cmds_before:], [])
        self.assertEqual(self.g.deleted, [])
        self.assertIn(self.name, self.sh.containers)
        self.assertEqual(self.state(), "starting")

    def test_a_completed_job_lets_unblock_proceed(self):
        self.job("completed")
        self.assertIsNone(self.cli.unblock(self.name, force=True))
        self.assertNotIn(self.name, self.sh.containers)
        self.assertEqual(self.state(), "gone")

    def test_without_a_completed_job_unblock_waits_for_the_window(self):
        for case in (None, ("in_progress", "alice/app"), ("completed", "bob/site")):
            with self.subTest(case=case):
                self.db.x("DELETE FROM jobs")
                if case:
                    self.job(*case)
                before = len(self.sh.cmds)
                self.assertIn("launch in progress", self.cli.unblock(self.name, force=True))
                self.assert_untouched(before)

    def test_a_completed_job_keeps_the_slot_until_the_container_is_gone(self):
        self.job("completed")
        with mock.patch("cipool.machines.LocalExecutor.list", return_value={self.name}):
            self.assertIsNotNone(self.cli.unblock(self.name, force=True))
        self.assertEqual(self.state(), "stopping")
        self.assertIsNone(self.cli.unblock(self.name, force=True))
        self.assertEqual(self.state(), "gone")

    def test_another_processs_client_refuses_even_after_a_completed_job(self):
        process = self.foreign_client()
        for done in (False, True):
            with self.subTest(done=done):
                if done:
                    self.job("completed")
                before = len(self.sh.cmds)
                message = self.cli.unblock(self.name, force=True)
                self.assertIn("belongs to another process" if done else "launch in progress", message)
                self.assertIsNone(process.poll())
                self.assert_untouched(before)
        process.kill()
        process.wait()
        # No exit was recorded, but the runner was created and has finished: there is no late create to wait for.
        self.assertIsNone(self.cli.unblock(self.name, force=True))
        self.assertEqual(self.state(), "gone")

    def test_this_processs_client_is_left_alone_unless_the_job_completed_and_the_operator_forces_it(self):
        from cipool import machines
        end_client_on_cleanup(self, self.name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=self.name)
        client = machines._LAUNCH_CLIENTS[self.name][0]
        item = {"name": self.name, "machine": "m1", "reason": "test"}
        before = len(self.sh.cmds)
        self.assertIn("launch in progress", self.e.unblock(self.name, force=True))
        self.job("completed")
        self.assertIn("launch in progress", self.e._unblock(item, auto=True))
        self.assertIsNone(client.poll())
        self.assert_untouched(before)
        self.assertIsNone(self.e.unblock(self.name, force=True))
        self.assertIsNotNone(client.poll(), "the client was ended before the slot was released")
        self.assertFalse(machines.launch_pending(self.name))
        self.assertNotIn(self.name, self.sh.containers)
        self.assertEqual(self.state(), "gone")


class LaunchMarkers(unittest.TestCase):
    """SIMULATED: durable launch markers (F-E, F-F, F-I). Fake GitHub, fake shell, fixed clock."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=1)

    def spawn_detached(self):
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        backend = DetachedBackend()
        with mock.patch("cipool.engine.executor_for", return_value=backend):
            self.e.dispatch(apply=True)
        return self.db.one("SELECT * FROM runners")

    def test_never_launched_stopping_row_keeps_its_slot_but_covers_no_demand(self):
        from cipool.machines import machine_labels
        add_machine(self.db, "m2", slots=1)
        labels = json.dumps(machine_labels(self.db.one("SELECT * FROM machines WHERE name='m1'")))
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,labels,never_launched)
                     VALUES('ghost','m1','alice/app','stopping',?,?,1)""", (NOW, labels))
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        plan = self.e.dispatch(apply=False)
        self.assertEqual((plan[0]["action"], plan[0]["machine"]), ("spawn", "m2"))
        free = {m["name"]: m["free"] for m in self.e._free_machines()}
        self.assertEqual(free, {"m1": 0, "m2": 1})  # m1's slot stays reserved for cleanup
        # A stopping row that did reach the executor (it recorded its registration first) still covers the job it
        # might have produced.
        self.db.x("UPDATE runners SET never_launched=0, runner_id=1")
        plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["action"], "covered")

    def test_refused_final_check_marks_the_row_never_launched(self):
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        real = self.e.gh.jit_config

        def jit_then_restrict(*args, **kwargs):
            result = real(*args, **kwargs)
            self.db.x("UPDATE machines SET allowed='someone-else' WHERE name='m1'")
            return result
        self.e.gh.jit_config = jit_then_restrict
        self.e.dispatch(apply=True)
        row = self.db.one("SELECT state, never_launched, launch_until FROM runners")
        self.assertEqual(row, {"state": "stopping", "never_launched": 1, "launch_until": None})
        self.assertEqual(docker_runs(self.sh), [])

    def test_unblock_from_another_process_refuses_while_the_launch_window_is_open(self):
        row = self.spawn_detached()
        self.assertEqual(row["launch_until"], NOW + 240)
        # A second engine on the same database models the CLI: it has no view of the controller's pending map.
        cli = Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW + 10)
        cmds_before = len(self.sh.cmds)
        message = cli.unblock(row["name"], force=True)
        self.assertIn("launch in progress", message)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "starting")
        self.assertEqual(self.g.deleted, [])
        self.assertFalse(any("docker rm" in " ".join(c) for c in self.sh.cmds[cmds_before:]))
        # After the window the forced cleanup proceeds and confirms removal.
        later = Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW + 300)
        self.assertIsNone(later.unblock(row["name"], force=True))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_operator_forced_unblock_ends_a_hung_client_after_the_window(self):
        """A real local `sleep` stands in for an attached launch client that never returns."""
        from cipool import machines
        row = self.spawn_detached()
        name = row["name"]
        end_client_on_cleanup(self, name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        client = machines._LAUNCH_CLIENTS[name][0]
        self.e.now = lambda: NOW + 300  # the durable window has ended; the client is still attached
        item = {"name": name, "machine": "m1", "reason": "test"}
        # Automatic cleanup keeps its conservative wait and leaves the client alone.
        self.assertIn("launch in progress", self.e._unblock(item, auto=True))
        self.assertIsNone(client.poll())
        self.assertEqual(self.g.deleted, [])
        # The operator's forced unblock terminates and reaps the client, deregisters it and re-reads the runtime,
        # but keeps the slot for a fresh window: a create the client already sent can still land.
        # CodeRabbit on 29b4be0: each phase is checked on its own slice, so the later reap cannot supply a command the
        # unblock should have sent.
        cmds_before = len(self.sh.cmds)
        self.assertIn("slot stays reserved", self.e.unblock(name, force=True))
        self.assertIsNotNone(client.poll())
        self.assertFalse(machines.launch_pending(name))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.assertTrue(self.g.deleted)
        unblocked = [" ".join(c) for c in self.sh.cmds[cmds_before:]]
        # After the client is reaped the runner is removed by name, not gated on a listing (a Failed pod is left out of
        # one), and the slot stays reserved for a fresh window instead of being released on that removal.
        self.assertTrue(any("docker rm -f -v " + name in c for c in unblocked), "the runner is removed after the reap")
        after_unblock = len(self.sh.cmds)
        self.e.now = lambda: NOW + 300 + self.e._launch_settle_s() + 1
        released = []
        real_x = self.db.x

        def note_release(sql, args=()):
            if "state='gone'" in sql:
                released.append(len(self.sh.cmds))
            return real_x(sql, args)
        with mock.patch.object(self.db, "x", side_effect=note_release):
            self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        reads = [c for c in self.sh.cmds[after_unblock:released[0]] if "docker ps" in " ".join(c)]
        self.assertTrue(reads, "the runtime is read again after the window, before the slot is released")

    def test_operator_forced_unblock_stops_a_container_found_after_reaping_the_client(self):
        from cipool import machines
        row = self.spawn_detached()
        name = row["name"]
        end_client_on_cleanup(self, name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        real_terminate = machines.terminate_launch

        def terminate_then_create(runner, wait_s=10, **kwargs):
            ended = real_terminate(runner, wait_s, **kwargs)
            self.sh.containers.add(runner)  # the runtime finished creating it as the client died
            return ended
        self.e.now = lambda: NOW + 300
        with mock.patch("cipool.engine.terminate_launch", side_effect=terminate_then_create):
            self.assertIn("slot stays reserved", self.e.unblock(name, force=True))
        self.assertNotIn(name, self.sh.containers)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def _forced_unblock_with_terminate_hook(self, hook):
        """Run an operator's forced unblock after the window; `hook` runs right after the client is reaped.
        Returns the result and the runtime commands issued after the client was reaped."""
        from cipool import machines
        row = self.spawn_detached()
        name = row["name"]
        after = []
        end_client_on_cleanup(self, name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        real_terminate = machines.terminate_launch

        def terminate_then(runner, wait_s=10, **kwargs):
            ended = real_terminate(runner, wait_s, **kwargs)
            hook(runner)
            after.append(len(self.sh.cmds))
            return ended
        self.e.now = lambda: NOW + 300
        with mock.patch("cipool.engine.terminate_launch", side_effect=terminate_then):
            result = self.e.unblock(name, force=True)
        return name, result, [" ".join(c) for c in self.sh.cmds[after[0]:]] if after else []

    def test_operator_forced_unblock_deletes_by_name_after_reaping_the_client(self):
        # A pod that reached Failed is left out of list() but still exists; the stop after the client is reaped must
        # not depend on the listing.
        name, result, later = self._forced_unblock_with_terminate_hook(lambda _runner: None)
        self.assertIn("slot stays reserved", result)
        self.assertNotIn(name, self.sh.containers)
        self.assertTrue(any("docker rm" in c and name in c for c in later), later)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_operator_forced_unblock_keeps_the_slot_for_a_create_that_lands_after_cleanup(self):
        """Ending the client does not cancel a create it already sent. Here the runtime creates the runner after the
        client is reaped and after both cleanup reads; the slot must stay reserved and a later reap must remove it."""
        from cipool import machines
        row = self.spawn_detached()
        name = row["name"]
        self.e.now = lambda: NOW + 300  # the durable window has ended; the client is still attached
        settle = self.e._launch_settle_s()
        end_client_on_cleanup(self, name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        self.assertIsNotNone(self.e.unblock(name, force=True))
        self.assertFalse(machines.launch_pending(name))
        # The create request lands now, after termination and after both runtime reads saw nothing.
        self.sh.containers.add(name)
        row = self.db.one("SELECT state, launch_until FROM runners")
        self.assertEqual(row["state"], "stopping", "the slot stays reserved while the late create can land")
        self.assertEqual(row["launch_until"], NOW + 300 + settle)
        self.assertIsNone(self.db.one("SELECT 1 FROM machines m WHERE slots>(SELECT COUNT(*) FROM runners "
                                      "WHERE machine=m.name AND state!='gone')"), "no free slot during the window")
        # Ordinary reap during the window touches nothing; once it ends, the late runner is removed before release.
        self.e.reap(apply=True)
        self.assertIn(name, self.sh.containers)
        self.e.now = lambda: NOW + 300 + settle + 1
        self.e.reap(apply=True)
        self.assertNotIn(name, self.sh.containers)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_operator_forced_unblock_rechecks_the_drain_guard_before_the_second_stop(self):
        name, result, later = self._forced_unblock_with_terminate_hook(lambda _runner: self.e.draining.set())
        self.assertIn("slot stays reserved", result)
        self.assertFalse(any("docker rm" in c for c in later), later)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_forced_unblock_leaves_a_client_that_exited_on_its_own_after_the_check(self):
        """The client exits after the pending check but before terminate_launch reaches it, so nothing is signalled.
        Its exit opens a fresh window, and nothing is stopped or deregistered while that window is open."""
        import signal
        from cipool import machines
        row = self.spawn_detached()
        name = row["name"]
        end_client_on_cleanup(self, name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name,
                                 on_failure=lambda code, refused=False: self.e.launch_failures.put(
                                     (name, "m1", code, self.e.now(), refused)))
        self.e.now = lambda: NOW + 300  # the durable window has ended; the client is still attached

        def exits_on_its_own(runner, wait_s=10, before_signal=None):
            os.killpg(machines._LAUNCH_CLIENTS[runner][0].pid, signal.SIGKILL)  # not this call's signal
            deadline = time.monotonic() + 5
            while machines.launch_pending(runner) and time.monotonic() < deadline:
                time.sleep(0.02)
            return not machines.launch_pending(runner)  # ended, and before_signal was never called
        cmds_before = len(self.sh.cmds)
        with mock.patch("cipool.engine.terminate_launch", side_effect=exits_on_its_own):
            self.assertIsNotNone(self.e.unblock(name, force=True))
        self.assertEqual(self.g.deleted, [], "the registration stays while the exit's window is open")
        self.assertFalse(any("docker rm" in " ".join(c) for c in self.sh.cmds[cmds_before:]))
        row = self.db.one("SELECT state, launch_until FROM runners")
        self.assertEqual(row["launch_until"], NOW + 300 + self.e._launch_settle_s(), "the window runs from the exit")
        self.assertNotIn((name, "m1"), self.e.intentional_stops)

    def test_stop_marks_only_a_client_that_has_not_exited_as_intentional(self):
        from cipool import machines
        stopped = []
        executor = SimpleNamespace(stop=stopped.append)
        exited = subprocess.Popen(["true"])
        exited.wait()
        running = subprocess.Popen(["sleep", "30"])
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        for name, process in (("r-exited", exited), ("r-running", running)):
            # The client is tracked and still pending, as between its exit report and the release of its mark.
            machines._LAUNCH_CLIENTS[name] = [process]
            machines._PENDING_LAUNCHES[name] = 1
            self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
            self.addCleanup(machines._PENDING_LAUNCHES.pop, name, None)
            self.assertTrue(machines.launch_pending(name))
            self.e._stop_runner_container(executor, {"name": name}, {"name": "m1"})
        self.assertEqual(stopped, ["r-exited", "r-running"])
        self.assertNotIn(("r-exited", "m1"), self.e.intentional_stops, "an exit before the stop keeps its own class")
        self.assertIn(("r-running", "m1"), self.e.intentional_stops)

    def test_fast_client_failure_is_reconciled_before_the_worker_is_penalized(self):
        """A client that fails at once while its pod or container still exists is held, not penalized by dispatch."""
        from cipool import machines
        queue_job(self.g, "alice/app", 1)
        self.e.collect()

        def created_then_failed(name, *_args, **_kwargs):
            self.sh.containers.add(name)
            raise RuntimeError("runner launch failed")
        with mock.patch.object(machines.LocalExecutor, "start", autospec=True,
                               side_effect=lambda _self, name, *a, **k: created_then_failed(name)):
            self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "failed")
        worker = self.db.one("SELECT fail_count, backoff_until FROM machines WHERE name='m1'")
        self.assertEqual(worker["fail_count"], 0, "dispatch does not penalize before reconciliation")
        self.assertLessEqual(worker["backoff_until"], NOW)
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"],
                         engine.LAUNCH_FAILURE_PENDING)
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 0)

    def test_synchronous_launch_failure_is_penalized_even_after_reap_released_the_slot(self):
        # Fluffle review of 6f734f6: the tick reaps before it records queued failures. A synchronous failure whose
        # window had expired by then was released by reap and then discarded as an exit caused by cleanup.
        from cipool import machines
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        with mock.patch.object(machines.LocalExecutor, "start", side_effect=RuntimeError("runner launch failed")):
            self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "failed")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 0)
        self.e.now = lambda: NOW + self.e._launch_settle_s() + 1  # the next tick runs after the window
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone", "reap released the slot first")
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 1)
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], engine.LAUNCH_FAILED)
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed' AND key='m1'"))

    def test_synchronous_refusal_penalty_rolls_back_with_a_failed_alert_claim_and_is_retried(self):
        from cipool import machines
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        broken = mock.patch.object(self.db, "atomic", side_effect=sqlite3.OperationalError("database is locked"))
        with mock.patch.object(machines.LocalExecutor, "start", side_effect=machines.LaunchRefused("refused")):
            with broken:
                self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "failed")
                with self.assertRaises(sqlite3.OperationalError):
                    self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 0,
                         "a failed claim commits no penalty")
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], "")
        self.e._record_delayed_launch_failures()  # the retry
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 1)
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], engine.LAUNCH_FAILED)
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed' AND key='m1'"))

    def test_a_fast_refusal_is_queued_before_a_failing_database_write(self):
        # Fluffle review of 5a79bd9: the write that marks the runner stopping fails after an immediate refusal. The
        # refusal must still be recorded, with its penalty and alert, once the database recovers.
        from cipool import machines
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        real_x = self.db.x

        def x(sql, args=()):
            if sql.startswith("UPDATE runners SET state='stopping'"):
                raise sqlite3.OperationalError("database is locked")
            return real_x(sql, args)
        with mock.patch.object(machines.LocalExecutor, "start", side_effect=machines.LaunchRefused("refused")):
            with mock.patch.object(self.db, "x", side_effect=x):
                with self.assertRaises(sqlite3.OperationalError):
                    self.e.dispatch(apply=True)
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 0)
        self.e._record_delayed_launch_failures()  # the next pass, after the database recovers
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 1)
        self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners"),
                         {"state": "stopping", "launch_outcome": engine.LAUNCH_FAILED})
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed' AND key='m1'"))

    def test_clean_exit_before_start_returns_sets_the_window_from_the_exit(self):
        settle = self.e._launch_settle_s()
        queue_job(self.g, "alice/app", 1)
        self.e.collect()

        class ExitsThenReturnsLate:
            def start(backend, name, _repo, _jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
                on_exit()  # the client exits cleanly at NOW
                self.e.now = lambda: NOW + 10  # start() returns 10 s later
        with mock.patch("cipool.engine.executor_for", return_value=ExitsThenReturnsLate()):
            self.e.dispatch(apply=True)
        self.e._absorb_launch_exits()
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"], NOW + settle)

    def test_a_stale_pending_mark_does_not_renew_the_window_past_the_exit(self):
        # Fluffle review of 752216c: the client exits at NOW + 105 and its exit is queued, but its pending mark is not
        # yet released when start() returns at NOW + 120. The exit, not the stale mark, sets the window.
        settle = self.e._launch_settle_s()
        queue_job(self.g, "alice/app", 1)
        self.e.collect()

        class ExitsWhileStillMarkedPending:
            def start(backend, name, _repo, _jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
                self.e.now = lambda: NOW + 105
                on_exit()
                self.e.now = lambda: NOW + 120
        with mock.patch("cipool.engine.executor_for", return_value=ExitsWhileStillMarkedPending()), \
                mock.patch("cipool.engine.launch_pending", return_value=True):
            self.e.dispatch(apply=True)
        self.e._absorb_launch_exits()
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"], NOW + 105 + settle)

    def test_an_immediate_failure_opens_the_window_from_the_failure(self):
        # Fluffle review of 752216c: the window write after the queued failure must not renew it from a later time.
        from cipool import machines
        settle = self.e._launch_settle_s()
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        real_x = self.db.x

        def x(sql, args=()):
            if sql.startswith("UPDATE runners SET state='stopping'"):
                self.e.now = lambda: NOW + 15  # the stopping write is slow
            return real_x(sql, args)
        with mock.patch.object(machines.LocalExecutor, "start", side_effect=RuntimeError("attach dropped")), \
                mock.patch.object(self.db, "x", side_effect=x):
            self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "failed")
        self.e._absorb_launch_exits()
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"], NOW + settle)

    def test_client_failure_after_a_recorded_job_does_not_penalize_the_worker(self):
        # The job completed before the queued failure was processed, so job_started_at is already cleared. The jobs table
        # still records the assignment, and that must stop the failure from counting as a launch failure.
        row = self.spawn_detached()
        self.db.x("UPDATE runners SET state='idle', job_started_at=NULL")
        self.db.x("""INSERT INTO jobs(id,run_id,repo,status,conclusion,runner_name,labels,created_at)
                      VALUES(77,77,'alice/app','completed','success',?,'[]',?)""", (row["name"], NOW - 60))
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0 WHERE name='m1'")
        self.e.launch_failures.put((row["name"], "m1", 1))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 0)

    def test_registration_survives_ordinary_cleanup_inside_the_window_without_a_client(self):
        row = self.spawn_detached()
        self.assertIsNotNone(row["runner_id"])
        # A failed attempt whose outcome is not definitive: no client attached, the window still open.
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.now = lambda: NOW + 10
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.e.now = lambda: NOW + 300
        self.e.reap(apply=True)
        self.assertTrue(self.g.deleted)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_definitive_spawn_failure_is_recorded_and_deregistered_inside_the_window(self):
        # Only a refusal before anything started is definitive: the executor raises LaunchRefused.
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        from cipool import machines
        with mock.patch.object(machines.LocalExecutor, "start", side_effect=machines.LaunchRefused("refused")):
            self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "failed")
        self.e._record_delayed_launch_failures()  # the next tick records the queued failure before it reaps
        row = self.db.one("SELECT * FROM runners")
        self.assertEqual((row["state"], row["launch_outcome"]), ("stopping", engine.LAUNCH_FAILED))
        self.assertIsNone(row["launch_until"])  # nothing started, so no launch window is held
        self.e.reap(apply=True)  # the same clock: no window pass has gone by
        self.assertTrue(self.g.deleted, "a definitive failure is deregistered promptly")
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone", "and its slot is released")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM runners WHERE machine='m1' AND state!='gone'")["n"], 0)

    def test_delayed_refusal_releases_its_slot_on_the_next_cleanup_pass(self):
        from cipool.machines import NO_BOUND_EXIT
        row = self.spawn_detached()
        self.e.launch_failures.put((row["name"], "m1", NO_BOUND_EXIT, NOW, True))
        self.e._record_delayed_launch_failures()
        self.assertIsNone(self.db.one("SELECT launch_until FROM runners")["launch_until"])
        self.e.reap(apply=True)
        self.assertTrue(self.g.deleted)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_launch_window_runs_from_the_client_exit_not_from_the_tick_that_records_it(self):
        row = self.spawn_detached()
        settle = self.e._launch_settle_s()
        # The client exited at NOW + 5; the tick processes the failure 50 s later.
        self.e.now = lambda: NOW + 55
        self.e.launch_failures.put((row["name"], "m1", 1, NOW + 5))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"], NOW + 5 + settle)

    def test_pending_failures_read_each_worker_once_per_pass(self):
        """An unreachable worker costs one runtime read per pass, not one per held runner."""
        add_machine(self.db, "m2", slots=2)
        for name in ("h1", "h2", "h3"):
            self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,launch_outcome)
                         VALUES(?,'m1','alice/app','starting',?,?)""", (name, NOW, engine.LAUNCH_FAILURE_PENDING))
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,launch_outcome)
                     VALUES('other','m2','alice/app','starting',?,?)""", (NOW, engine.LAUNCH_FAILURE_PENDING))
        reads = []

        class Listing:
            def __init__(self, machine):
                self.machine = machine["name"]

            def list(self):
                reads.append(self.machine)
                if self.machine == "m1":
                    raise TimeoutError("unreachable")
                return set()
        with mock.patch("cipool.engine.executor_for", side_effect=lambda machine, *_: Listing(machine)):
            self.e._record_delayed_launch_failures()
        self.assertEqual(sorted(reads), ["m1", "m2"])
        held = {r["name"]: r["launch_outcome"] for r in self.db.q("SELECT name, launch_outcome FROM runners")}
        # The unreachable worker's runners stay held; the reachable worker's runner is confirmed absent and recorded.
        self.assertEqual(held, {"h1": engine.LAUNCH_FAILURE_PENDING, "h2": engine.LAUNCH_FAILURE_PENDING,
                                "h3": engine.LAUNCH_FAILURE_PENDING, "other": ""})

    def test_runtime_absent_spawn_failure_waits_for_the_launch_window(self):
        # An empty runtime read after a failed start is not proof that no container will be created later.
        self.sh.fail_start = True
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "failed")
        row = self.db.one("SELECT * FROM runners")
        self.assertEqual(row["launch_outcome"], "")
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "the registration stays until the window has ended")
        self.e.now = lambda: NOW + 1000
        self.e.reap(apply=True)
        self.assertTrue(self.g.deleted)

    def test_spawn_failure_with_an_unreadable_runtime_is_not_definitive(self):
        self.sh.fail_start = True
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        original = self.e.run
        self.e.run = lambda cmd, **kw: (SimpleNamespace(returncode=1, stdout="", stderr="")
                                        if "docker ps" in " ".join(cmd) else original(cmd, **kw))
        self.addCleanup(setattr, self.e, "run", original)
        self.e.dispatch(apply=True)
        # The queued failure is handled while the runtime still cannot be read: it is held, and nobody is penalized.
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"],
                         engine.LAUNCH_FAILURE_PENDING)
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)
        self.e.run = original
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "the runtime may still create it; wait for the window")

    def test_refused_watchdog_launch_is_definitive_and_names_the_missing_tools(self):
        from cipool.machines import NO_BOUND_EXIT
        original = self.e.run
        self.e.run = lambda cmd, **kw: (SimpleNamespace(returncode=NO_BOUND_EXIT, stdout="", stderr="")
                                        if "docker run" in " ".join(cmd) else original(cmd, **kw))
        self.e.cfg["runner"]["worker_lifetime_watchdog"] = True
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertIn("neither a timeout that accepts -k nor perl", plan[0]["reason"])
        self.e._record_delayed_launch_failures()
        self.assertIn("neither a timeout that accepts -k nor perl",
                      self.db.one("SELECT detail FROM alerts WHERE kind='spawn-failed'")["detail"])
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], engine.LAUNCH_FAILED)

    def test_delayed_refusal_is_reported_with_the_missing_tools(self):
        from cipool.machines import NO_BOUND_EXIT
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','starting',?)",
                  (NOW,))
        self.sh.containers.add("r1")  # even if a stale listing showed it, a refusal started nothing
        self.e.launch_failures.put(("r1", "m1", NO_BOUND_EXIT, NOW, True))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners"),
                         {"state": "stopping", "launch_outcome": engine.LAUNCH_FAILED})
        self.assertIn("neither a timeout that accepts -k nor perl",
                      self.db.one("SELECT detail FROM machines WHERE name='m1'")["detail"])

    def test_engine_adds_the_launch_columns_to_an_older_database(self):
        import sqlite3
        if sqlite3.sqlite_version_info < (3, 35, 0):
            self.skipTest("ALTER TABLE DROP COLUMN needs SQLite 3.35 or newer")
        self.db.x("ALTER TABLE runners DROP COLUMN launch_until")
        self.db.x("ALTER TABLE runners DROP COLUMN never_launched")
        self.db.x("ALTER TABLE runners DROP COLUMN launch_outcome")
        Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW)
        Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW)  # idempotent
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('old','m1','alice/app','starting',?)", (NOW,))
        self.assertEqual(self.db.one("SELECT launch_until, never_launched, launch_outcome FROM runners"),
                         {"launch_until": None, "never_launched": 0, "launch_outcome": ""})

    def test_client_exit_is_not_launch_completion_for_cleanup(self):
        row = self.spawn_detached()
        name, machine = row["name"], self.db.one("SELECT * FROM machines WHERE name='m1'")
        # Inside the window, with no client attached, ordinary cleanup leaves GitHub and the runtime alone: the
        # launch may still create the runner, and deleting its registration would strand it.
        cmds_before = len(self.sh.cmds)
        self.assertFalse(self.e._cleanup_runner(self.db.one("SELECT * FROM runners"), machine))
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.sh.cmds[cmds_before:], [])
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        # After the window, the remote launch creates the container just after the stop saw none.
        self.e.now = lambda: NOW + 300
        original = self.e.run

        def late_create(command, **kwargs):
            result = original(command, **kwargs)
            if "docker rm" in " ".join(command):
                self.sh.containers.add(name)
            return result
        self.e.run = late_create
        self.assertFalse(self.e._cleanup_runner(self.db.one("SELECT * FROM runners"), machine))
        self.e.run = original
        self.assertTrue(self.g.deleted)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        # A later pass removes it and confirms absence on a subsequent read.
        self.assertTrue(self.e._cleanup_runner(self.db.one("SELECT * FROM runners"), machine))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")


class LifecycleFollowups(unittest.TestCase):
    """SIMULATED: fake GitHub, fake shell, fixed clock; real local `sleep` processes stand in for launch clients."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=1)
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        with mock.patch("cipool.engine.executor_for", return_value=DetachedBackend()):
            self.e.dispatch(apply=True)
        self.row = self.db.one("SELECT * FROM runners")
        self.name = self.row["name"]
        self.settle = self.e._launch_settle_s()
        self.assertEqual(self.row["launch_until"], NOW + self.settle)

    def until(self):
        return self.db.one("SELECT launch_until FROM runners")["launch_until"]

    def test_queued_exit_extends_the_window_before_reap_acts_on_the_old_one(self):
        # The client exited at NOW + 239; the next tick starts after the spawn-time window has ended.
        self.db.x("UPDATE runners SET state='stopping'")  # cleanup is due on the old window
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 239, False))
        self.e.now = lambda: NOW + 241
        # Only the tick's own ordering is under test: inventory, GitHub and worker probes are left out.
        with mock.patch.object(self.e, "_sync_inventory"), mock.patch.object(self.e, "collect"), \
                mock.patch.object(self.e, "reconcile_machines"):
            self.e.tick()
        self.assertEqual(self.g.deleted, [], "the registration is kept for the window that runs from the exit")
        self.assertEqual(self.until(), NOW + 239 + self.settle)

    def test_exit_arriving_during_reap_is_recorded_before_deregistration(self):
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.now = lambda: NOW + 241

        def exits_now(name):
            # The client exits just as cleanup sees it no longer pending; its event is already queued.
            self.e.launch_failures.put((name, "m1", 1, NOW + 240.5, False))
            return False
        with mock.patch("cipool.engine.launch_pending", side_effect=exits_now):
            self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.until(), NOW + 240.5 + self.settle)

    def test_fresh_failure_persists_its_window_even_while_the_runtime_lists_the_runner(self):
        self.sh.containers.add(self.name)
        self.e.now = lambda: NOW + 239
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 239, False))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"],
                         engine.LAUNCH_FAILURE_PENDING)
        self.assertEqual(self.until(), NOW + 239 + self.settle)
        # The runtime recovers and reports absence: the held failure is recorded without moving the window again.
        self.sh.containers.discard(self.name)
        self.e.now = lambda: NOW + 300
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.until(), NOW + 239 + self.settle)
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "still inside the window that runs from the exit")

    def test_fresh_failure_persists_its_window_when_the_runtime_cannot_be_read(self):
        class Unreadable:
            def list(self):
                raise TimeoutError("unreachable")
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 200, False))
        with mock.patch("cipool.engine.executor_for", return_value=Unreadable()):
            self.e._record_delayed_launch_failures()
        self.assertEqual(self.until(), NOW + 200 + self.settle)

    def test_failures_are_taken_off_the_queue_before_the_runtime_is_read(self):
        add_machine(self.db, "m2", slots=1)
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('b','m1','alice/app','starting',?)""",
                  (NOW,))
        listings = [set(), {"b"}]

        class Listing:
            def list(inner):
                if len(listings) == 2:
                    # B is created after this listing was taken, then its client drops.
                    self.e.launch_failures.put(("b", "m1", 1, NOW, False))
                return listings.pop(0)
        self.e.launch_failures.put((self.name, "m1", 1, NOW, False))
        with mock.patch("cipool.engine.executor_for", return_value=Listing()):
            self.e._record_delayed_launch_failures()
            self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners WHERE name='b'"),
                             {"state": "starting", "launch_outcome": ""}, "B is not judged on a listing older than it")
            self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners WHERE name='b'"),
                         {"state": "starting", "launch_outcome": engine.LAUNCH_FAILURE_PENDING})

    def test_held_failure_is_not_cleared_by_registration_alone(self):
        self.db.x("UPDATE runners SET launch_outcome=?, state='idle', seen_at=?", (engine.LAUNCH_FAILURE_PENDING, NOW))
        self.db.x("UPDATE machines SET fail_count=0")
        self.sh.containers.add(self.name)
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"],
                         engine.LAUNCH_FAILURE_PENDING, "online and idle is not a job")
        self.sh.containers.discard(self.name)
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)

    def test_held_failure_is_cleared_by_a_completed_job(self):
        self.db.x("UPDATE runners SET launch_outcome=?, state='idle', seen_at=?", (engine.LAUNCH_FAILURE_PENDING, NOW))
        self.db.x("UPDATE machines SET fail_count=0")
        self.db.x("""INSERT INTO jobs(id,run_id,repo,status,conclusion,runner_name,labels,created_at)
                      VALUES(78,78,'alice/app','completed','success',?,'[]',?)""", (self.name, NOW))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], "")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)

    def test_runtime_exit_86_follows_normal_reconciliation(self):
        from cipool.machines import NO_BOUND_EXIT
        self.e.launch_failures.put((self.name, "m1", NO_BOUND_EXIT, NOW + 5, False))
        self.e._record_delayed_launch_failures()
        row = self.db.one("SELECT state, launch_outcome, launch_until FROM runners")
        self.assertEqual(row, {"state": "stopping", "launch_outcome": "", "launch_until": NOW + 5 + self.settle})
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "not a refusal: the registration waits for the window")

    def test_cleanup_remembers_online_even_if_a_later_lookup_is_empty(self):
        for reachable, statuses in ((True, ["online", None]), (True, [None, "online"]),
                                    (False, ["online"]), (False, ["offline"]), (True, [None, None])):
            with self.subTest(reachable=reachable, statuses=statuses):
                self.db.x("""UPDATE runners SET state='stopping', stop_reason='withdrawn', seen_at=NULL,
                             ever_online=0, launch_until=?""", (NOW - 60,))
                row = self.db.one("SELECT * FROM runners")
                replies = [[dict(name=self.name, id=101, status=status, busy=False)] if status else []
                           for status in statuses]
                with mock.patch.object(self.e.gh, "runners", side_effect=replies), \
                        mock.patch("cipool.engine.launch_pending", return_value=True):
                    if reachable:
                        self.e._cleanup_runner(row, self.db.one("SELECT * FROM machines"), reconcile_runtime=True)
                    else:
                        self.e._deregister_withdrawn(row)
                self.e.intentional_stops.add((self.name, "m1"))
                self.e.launch_failures.put((self.name, "m1", 137, NOW, False))
                self.e._absorb_launch_exits()
                self.assertEqual(self.until(), NOW - 60 if "online" in statuses else NOW + self.settle)
                self.e._exit_events.clear()

    def test_offline_poll_before_withdrawal_preserves_the_online_sighting(self):
        repo = self.db.one("SELECT * FROM repos WHERE full_name='alice/app'")
        runner = {"name": self.name, "id": 101, "status": "online", "busy": False}
        self.g.runners_["alice/app"] = [runner]
        self.e._sync_runners(repo)
        runner["status"] = "offline"
        self.e._sync_runners(repo)
        self.db.x("UPDATE runners SET stop_reason='withdrawn'")
        before = self.until()
        self.e.intentional_stops.add((self.name, "m1"))
        self.e.launch_failures.put((self.name, "m1", 137, NOW + 60, False))
        self.e._absorb_launch_exits()
        self.assertEqual(self.until(), before)

    def test_an_intentional_exit_opens_a_window_only_for_a_withdrawn_runner_never_seen(self):
        stale, exit_at = NOW - 100, NOW + 60
        cases = (
            ("withdrawn never seen", "withdrawn", None, True, False, exit_at + self.settle),
            ("withdrawn seen online", "withdrawn", NOW + 10, True, False, stale),
            ("not withdrawn", "", None, True, False, stale),
            ("refused", "withdrawn", None, False, True, stale),
            ("intentional refusal", "withdrawn", None, True, True, stale),
        )
        for label, reason, seen, intentional, refused, expected in cases:
            with self.subTest(case=label):
                self.db.x("UPDATE runners SET launch_until=?, stop_reason=?, seen_at=? WHERE name=?",
                          (stale, reason, seen, self.name))
                if intentional:
                    self.e.intentional_stops.add((self.name, "m1"))
                self.e.launch_failures.put((self.name, "m1", 137, exit_at, refused))
                self.e._absorb_launch_exits()
                self.assertEqual(self.until(), expected)
                self.e.intentional_stops.discard((self.name, "m1"))
                self.e._exit_events.clear()

    def foreign_client(self, start=None):
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        from cipool.machines import process_start
        self.db.x("UPDATE runners SET state='stopping', launch_client_pid=?, launch_owner_pid=?, launch_client_start=?",
                  (process.pid, os.getpid() + 1, start or process_start(process.pid)))
        return process

    def test_ordinary_cleanup_keeps_the_registration_while_a_foreign_client_runs(self):
        process = self.foreign_client()
        self.e.now = lambda: NOW + 300  # the durable window has ended
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "deleting it would strand a runner the client may still create")
        process.kill()
        process.wait()
        # Its exit was never recorded, so the window runs from when cleanup saw it gone; cleanup proceeds after that.
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.until(), NOW + 300 + self.settle)
        self.e.now = lambda: NOW + 300 + self.settle + 1
        self.e.reap(apply=True)
        self.assertTrue(self.g.deleted)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_a_reused_pid_does_not_block_unblock(self):
        from cipool.machines import process_start
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        method = process_start(process.pid).split(":", 1)[0]
        self.foreign_client(start=method + ":an-earlier-process")
        self.db.x("UPDATE runners SET launch_client_pid=?", (process.pid,))
        self.e.now = lambda: NOW + 300
        self.assertFalse(self.e._client_elsewhere(self.name))
        # The recorded client is gone and its exit was never recorded: the window runs from now, then unblock proceeds.
        self.assertIn("launch in progress", self.e.unblock(self.name, force=True))
        self.e.now = lambda: NOW + 300 + self.settle + 1
        self.assertIsNone(self.e.unblock(self.name, force=True))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_forced_unblock_ends_the_client_before_github_and_keeps_the_slot_if_github_fails(self):
        from cipool import machines
        end_client_on_cleanup(self, self.name)
        # The same exit callback _spawn registers, so the forced stop's exit really reaches the engine's queue.
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=self.name,
                                 on_failure=lambda code, refused=False: self.e.launch_failures.put(
                                     (self.name, "m1", code, self.e.now(), refused)))
        client = machines._LAUNCH_CLIENTS[self.name][0]
        self.e.now = lambda: NOW + 300
        with mock.patch.object(self.e.gh, "runners", side_effect=GHError(502)):
            message = self.e.unblock(self.name, force=True)
        self.assertIn("cleanup failed", message)
        self.assertIsNotNone(client.poll(), "the client was ended before the GitHub call")
        self.assertFalse(machines.launch_pending(self.name))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping", "the slot stays reserved")
        # Ending the client opened one fresh window from the termination, for a create it had already sent. Its exit
        # was caused on purpose: it is not a failed launch and does not extend that window. A retry after it completes.
        self.assertFalse(self.e.launch_failures.empty(), "the forced stop's exit was reported")
        self.e._record_delayed_launch_failures()
        self.assertTrue(self.e.launch_failures.empty())
        self.assertEqual(self.until(), NOW + 300 + self.settle)
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)
        self.e.now = lambda: NOW + 300 + self.settle + 1
        self.assertIsNone(self.e.unblock(self.name, force=True))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_matching_owner_pid_alone_does_not_make_a_client_local(self):
        # A replacement controller given the PID of the one that started a still-running client does not track it.
        process = self.foreign_client()
        self.db.x("UPDATE runners SET launch_owner_pid=?", (os.getpid(),))
        self.assertTrue(self.e._client_elsewhere(self.name))
        self.e.now = lambda: NOW + 300
        self.assertIn("belongs to another process", self.e.unblock(self.name, force=True))
        self.assertEqual(self.g.deleted, [])
        process.kill()
        process.wait()

    def test_exit_window_write_is_retried_after_a_database_error(self):
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 239, False))
        original = self.db.x
        failures = []

        def flaky(sql, *args):
            if "launch_until=MAX" in sql and not failures:
                failures.append(sql)
                raise sqlite3.OperationalError("database is locked")
            return original(sql, *args)
        with mock.patch.object(self.db, "x", side_effect=flaky):
            with self.assertRaises(sqlite3.OperationalError):
                self.e._absorb_launch_exits()
        self.e.now = lambda: NOW + 241
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "the retried write kept the window that runs from the exit")
        self.assertEqual(self.until(), NOW + 239 + self.settle)

    def test_unconfirmed_termination_does_not_keep_the_intentional_stop_mark(self):
        self.e.now = lambda: NOW + 300
        marked = []

        def signalled_but_unconfirmed(_name, before_signal=None, **_kwargs):
            # Fluffle review of 752216c: the signal is sent (which sets the mark), but the client outlives the wait.
            self.assertTrue(before_signal())
            marked.append((self.name, "m1") in self.e.intentional_stops)
            return False
        with mock.patch("cipool.engine.launch_pending", return_value=True), \
                mock.patch("cipool.engine.terminate_launch", side_effect=signalled_but_unconfirmed):
            self.e.unblock(self.name, force=True)
        self.assertEqual(marked, [True], "the mark was set before the termination")
        self.assertNotIn((self.name, "m1"), self.e.intentional_stops)
        # The client later fails on its own: that exit gets the normal window and failure handling.
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 400, False))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.until(), NOW + 400 + self.settle)
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)

    def test_automatic_unblock_persists_an_exit_queued_after_the_ticks_drain(self):
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.now = lambda: NOW + 241
        exited = []

        def exits_now(name):
            # The client fails after the tick's drain: its exit is queued, then its pending mark is released.
            if not exited:
                exited.append(name)
                self.e.launch_failures.put((name, "m1", 1, NOW + 240.5, False))
            return False
        with mock.patch("cipool.engine.launch_pending", side_effect=exits_now):
            message = self.e._unblock({"name": self.name, "machine": "m1", "reason": "stuck"}, auto=True)
        self.assertIn("launch in progress", message)
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.until(), NOW + 240.5 + self.settle)


    @contextlib.contextmanager
    def fail_penalty_once(self):
        """Abort the worker-penalty statement inside the real SQLite transaction while the block runs. DB.atomic is not
        mocked, so whatever that transaction wrote before the penalty must roll back with it."""
        self.db.script("""CREATE TRIGGER inject_penalty_failure BEFORE UPDATE OF fail_count ON machines
                          BEGIN SELECT RAISE(ABORT, 'injected penalty failure'); END""")
        try:
            yield
        finally:
            self.db.script("DROP TRIGGER IF EXISTS inject_penalty_failure")

    def test_a_failed_handler_keeps_its_event_and_every_event_behind_it(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('b','m1','alice/app','starting',?)",
                  (NOW,))
        self.db.x("UPDATE machines SET fail_count=0")
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 5, False))
        self.e.launch_failures.put(("b", "m1", 1, NOW + 5, False))
        with self.fail_penalty_once():
            with self.assertRaises(sqlite3.DatabaseError):
                self.e._record_delayed_launch_failures()
        self.assertEqual({r["name"]: r["state"] for r in self.db.q("SELECT name, state FROM runners")},
                         {self.name: "starting", "b": "starting"}, "the runner transition rolled back with the penalty")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 2, "both exits counted once")
        self.assertEqual({r["name"]: r["state"] for r in self.db.q("SELECT name, state FROM runners")},
                         {self.name: "stopping", "b": "stopping"})

    def test_held_failure_keeps_its_mark_until_the_penalty_commits(self):
        self.db.x("UPDATE runners SET state='gone', launch_outcome=?", (engine.LAUNCH_FAILURE_PENDING,))
        self.db.x("UPDATE machines SET fail_count=0")
        with self.fail_penalty_once():
            with self.assertRaises(sqlite3.DatabaseError):
                self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"],
                         engine.LAUNCH_FAILURE_PENDING, "the outcome did not commit without the penalty")
        self.e._record_delayed_launch_failures()
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], engine.LAUNCH_FAILED)
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)

    def test_failure_transition_and_penalty_commit_together(self):
        from cipool.machines import NO_BOUND_EXIT
        self.db.x("UPDATE machines SET fail_count=0")
        self.e.launch_failures.put((self.name, "m1", NO_BOUND_EXIT, NOW + 5, True))
        with self.fail_penalty_once():
            with self.assertRaises(sqlite3.DatabaseError):
                self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners"),
                         {"state": "starting", "launch_outcome": ""})
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners"),
                         {"state": "stopping", "launch_outcome": engine.LAUNCH_FAILED})
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)

    def test_refusal_is_recorded_after_cleanup_has_released_the_runner(self):
        from cipool.machines import NO_BOUND_EXIT
        self.db.x("UPDATE runners SET state='gone'")
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0")
        self.e.launch_failures.put((self.name, "m1", NO_BOUND_EXIT, NOW + 5, True))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state, launch_outcome FROM runners"),
                         {"state": "gone", "launch_outcome": engine.LAUNCH_FAILED})
        worker = self.db.one("SELECT fail_count, backoff_until, detail FROM machines")
        self.assertEqual(worker["fail_count"], 1)
        self.assertGreater(worker["backoff_until"], NOW)
        self.assertIn("neither a timeout that accepts -k nor perl", worker["detail"])

    def test_forced_unblock_signals_nothing_once_drain_has_begun(self):
        from cipool import machines
        end_client_on_cleanup(self, self.name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=self.name)
        client = machines._LAUNCH_CLIENTS[self.name][0]
        self.e.now = lambda: NOW + 300
        self.e.draining.set()
        self.e.unblock(self.name, force=True)
        self.assertIsNone(client.poll(), "the client was not signalled after drain began")
        self.assertTrue(machines.launch_pending(self.name))
        self.assertNotIn((self.name, "m1"), self.e.intentional_stops)
        self.assertEqual(self.g.deleted, [])

    def test_slot_stays_reserved_when_the_post_termination_window_write_fails(self):
        from cipool import machines
        end_client_on_cleanup(self, self.name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=self.name,
                                 on_failure=lambda code, refused=False: self.e.launch_failures.put(
                                     (self.name, "m1", code, self.e.now(), refused)))
        client = machines._LAUNCH_CLIENTS[self.name][0]
        self.e.now = lambda: NOW + 300
        real = self.e._extend_launch_window

        def fail_after_termination(name, since=None):
            if since is None:
                raise sqlite3.OperationalError("database is locked")
            return real(name, since)
        with mock.patch.object(self.e, "_extend_launch_window", side_effect=fail_after_termination):
            with self.assertRaises(sqlite3.OperationalError):
                self.e.unblock(self.name, force=True)
        self.assertIsNotNone(client.poll(), "the client was ended")
        # The next pass treats the exit as intentional, so only the fence written before the signal holds the slot.
        self.e.now = lambda: NOW + 301
        for _ in range(2):
            self.e._absorb_launch_exits()
            self.e.reap(apply=True)
            self.e._record_delayed_launch_failures()
        self.assertEqual(self.g.deleted, [], "the registration is kept for a create the client already sent")
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.e.now = lambda: self.until() + 1
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    # --- Fluffle round on abc26b6 ------------------------------------------------------------------------------------

    def test_a_failed_notification_claim_rolls_back_the_penalty_with_it(self):
        # An open spawn-failed alert still owes its notification. The claim of that notification fails inside the
        # penalty's transaction, so the retry counts the failure once and notifies once.
        self.db.x("UPDATE machines SET fail_count=0")
        self.db.x("""INSERT INTO alerts(ts,kind,key,detail,notification_pending)
                     VALUES(?, 'spawn-failed', 'm1', 'm1: runner launch failed', 1)""", (NOW,))
        sent = []
        self.e.notify = lambda *args: sent.append(args)
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 5, False))
        self.db.script("""CREATE TRIGGER inject_claim_failure BEFORE UPDATE OF notification_pending ON alerts
                          BEGIN SELECT RAISE(ABORT, 'injected claim failure'); END""")
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.e._record_delayed_launch_failures()
        finally:
            self.db.script("DROP TRIGGER IF EXISTS inject_claim_failure")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)
        self.assertEqual(len(sent), 1)

    def test_a_demand_whose_client_still_runs_stays_covered_after_the_window(self):
        add_machine(self.db, "m2", slots=1)
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.now = lambda: NOW + self.settle + 1  # the window has ended, the runtime never listed the runner
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + self.settle,))
        with mock.patch("cipool.engine.launch_pending", side_effect=lambda name: name == self.name):
            plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["action"], "covered", "a second runner must not be launched for the same job")
        # With no live client the expired window no longer covers it.
        plan = self.e.dispatch(apply=False)
        self.assertEqual((plan[0]["action"], plan[0]["machine"]), ("spawn", "m2"))

    def test_a_client_that_exits_while_dispatch_prepares_keeps_demand_covered(self):
        # Fluffle review of 5a79bd9: the client was pending when dispatch began, then exits before dispatch checks it.
        # Its exit (queued, not yet persisted) opens a new window, so the job must stay covered on this pass.
        from cipool import machines
        add_machine(self.db, "m2", slots=1)
        self.db.x("UPDATE runners SET state='stopping'")
        exited_at = NOW + self.settle + 0.5
        self.e.now = lambda: NOW + self.settle + 1
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + self.settle,))
        machines._PENDING_LAUNCHES[self.name] = 1
        self.addCleanup(machines._PENDING_LAUNCHES.pop, self.name, None)

        real_q = self.db.q

        def exits_while_windows_are_read(sql, args=()):
            if "window_open" in sql and machines._PENDING_LAUNCHES.pop(self.name, None):
                # The monitor queues the exit, then releases the pending mark.
                self.e.launch_failures.put((self.name, "m1", 0, exited_at, False))
            return real_q(sql, args)
        with mock.patch.object(self.db, "q", side_effect=exits_while_windows_are_read):
            plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["action"], "covered", "a second runner must not be launched for the same job")
        # The next pass reads the window that the exit opened.
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "covered")
        self.assertEqual(self.until(), exited_at + self.settle)

    def test_a_foreign_client_that_ended_after_the_window_is_reconciled_before_coverage_drops(self):
        # Fluffle review of 752216c: another controller's client exited after its window ended, with no exit persisted.
        # Dispatch opens the observation-based window, as _client_elsewhere does, instead of placing a second runner.
        add_machine(self.db, "m2", slots=1)
        process = self.foreign_client()
        process.kill()
        process.wait()
        seen = NOW + self.settle + 1
        self.e.now = lambda: seen
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + self.settle,))
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "covered")
        self.assertEqual(self.until(), seen + self.settle)
        self.assertIsNone(self.db.one("SELECT launch_client_pid FROM runners")["launch_client_pid"])
        # Placement is allowed again once that window ends.
        self.e.now = lambda: seen + self.settle + 1
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (seen + self.settle,))
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "spawn")

    def test_a_running_foreign_client_keeps_demand_covered_after_the_window(self):
        add_machine(self.db, "m2", slots=1)
        process = self.foreign_client()
        self.e.now = lambda: NOW + self.settle + 1
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + self.settle,))
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "covered")
        process.kill()
        process.wait()
        # Its end was never persisted: the window opens from now (Fluffle review of 752216c), and placement resumes
        # after it (see the test above).
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "covered")
        self.e.now = lambda: NOW + 2 * self.settle + 2
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + 2 * self.settle + 1,))
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "spawn")

    def forced_unblock_with_fence_hook(self, hook):
        """Start a real attached client wired like _spawn, then force-unblock it after the window. `hook(client)` runs
        right after the termination fence is written."""
        from cipool import machines
        end_client_on_cleanup(self, self.name)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=self.name,
                                 on_failure=lambda code, refused=False: self.e.launch_failures.put(
                                     (self.name, "m1", code, self.e.now(), refused)))
        client = machines._LAUNCH_CLIENTS[self.name][0]
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.now = lambda: NOW + 300
        real = self.e._extend_launch_window

        def extend(name, since=None):
            real(name, since)
            if since is not None:
                hook(client)
        with mock.patch.object(self.e, "_extend_launch_window", side_effect=extend):
            message = self.e.unblock(self.name, force=True)
        return client, message

    def test_drain_during_the_fence_write_signals_nothing_and_restores_the_window(self):
        from cipool import machines
        client, _message = self.forced_unblock_with_fence_hook(lambda _client: self.e.draining.set())
        self.assertIsNone(client.poll(), "the client was signalled after drain began")
        self.assertTrue(machines.launch_pending(self.name))
        self.assertEqual(self.until(), NOW + self.settle, "the fence was taken down")
        self.assertNotIn((self.name, "m1"), self.e.intentional_stops)
        self.assertEqual(self.g.deleted, [])

    def test_a_client_that_fails_on_its_own_during_the_fence_keeps_its_failure(self):
        from cipool import machines

        def fails_now(client):
            client.kill()  # not the forced stop: the client dies while the fence is being written
            deadline = time.time() + 5
            while machines.launch_pending(self.name) and time.time() < deadline:
                time.sleep(0.02)
        self.db.x("UPDATE machines SET fail_count=0")
        self.forced_unblock_with_fence_hook(fails_now)
        self.assertNotIn((self.name, "m1"), self.e.intentional_stops, "no signal was sent, so nothing was intentional")
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1, "the failure was kept")

    # --- CodeRabbit and Fluffle reviews of bd52b0e ------------------------------------------------------------------

    def signal_moments(self):
        """Patch the engine's terminate_launch to record (clock, launch_until) when the first signal is allowed."""
        from cipool import machines
        seen = []

        def terminate(name, before_signal=None, **kwargs):
            def check():
                allowed = before_signal()
                if allowed:
                    seen.append((self.e.now(), self.until()))
                return allowed
            return machines.terminate_launch(name, before_signal=check, **kwargs)
        return seen, mock.patch("cipool.engine.terminate_launch", side_effect=terminate)

    def test_the_termination_fence_covers_a_termination_that_begins_after_its_write(self):
        # CodeRabbit on bd52b0e: the fence's clock was read before its own write and the checks after it, so a slow
        # write let the termination run past the fence.
        seen, patch = self.signal_moments()

        def slow_write(_client):
            self.e.now = lambda: NOW + 300 + 20  # the fence write and the drain checks took 20 s
        with patch:
            self.forced_unblock_with_fence_hook(slow_write)
        self.assertEqual(len(seen), 1, "the client was signalled")
        signalled_at, fence = seen[0]
        self.assertGreaterEqual(fence, signalled_at + engine.TERMINATE_BOUND_S + self.settle)

    def test_a_termination_that_would_start_after_the_fence_margin_signals_nothing(self):
        from cipool import machines
        seen, patch = self.signal_moments()

        def too_slow(_client):
            self.e.now = lambda: NOW + 300 + engine.TERMINATE_FENCE_MARGIN_S + 1
        with patch:
            client, _message = self.forced_unblock_with_fence_hook(too_slow)
        self.assertEqual(seen, [])
        self.assertIsNone(client.poll(), "the client was not signalled")
        self.assertTrue(machines.launch_pending(self.name))
        self.assertEqual(self.until(), NOW + self.settle, "the fence was taken down")
        self.assertNotIn((self.name, "m1"), self.e.intentional_stops)

    def test_a_launch_whose_registration_was_deleted_covers_no_demand(self):
        # CodeRabbit on bd52b0e: a forced unblock deletes the registration but keeps the row's window for a late
        # container. That row can no longer take the job, so it must not keep the job covered.
        add_machine(self.db, "m2", slots=1)
        self.assertIsNotNone(self.row["runner_id"], "the launch recorded its registration at spawn")
        self.db.x("UPDATE runners SET state='stopping'")
        self.e.now = lambda: NOW + 10  # the window is open
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + 10,))
        self.assertEqual(self.e.dispatch(apply=False)[0]["action"], "covered")
        self.db.x("UPDATE runners SET runner_id=NULL")  # what _cleanup_runner writes after delete_runner
        plan = self.e.dispatch(apply=False)
        self.assertEqual((plan[0]["action"], plan[0]["machine"]), ("spawn", "m2"))
        free = {m["name"]: m["free"] for m in self.e._free_machines()}
        self.assertEqual(free["m1"], 0, "the slot stays reserved for a late container")

    def test_a_spontaneous_failure_is_penalized_even_when_reap_released_the_runner_first(self):
        # Fluffle on bd52b0e: the tick ran after the exit's window had ended, so reap marked the row gone before the
        # failure was classified, and the failure was dropped as if cleanup had caused it.
        self.db.x("UPDATE runners SET state='stopping'")
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0")
        self.e.launch_failures.put((self.name, "m1", 1, NOW + 5, False))
        self.e.now = lambda: NOW + 5 + self.settle + 1
        self.e._absorb_launch_exits()
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)
        self.assertEqual(self.db.one("SELECT launch_outcome FROM runners")["launch_outcome"], engine.LAUNCH_FAILED)

    def test_an_exit_cleanup_caused_is_not_penalized_after_the_runner_is_released(self):
        self.db.x("UPDATE runners SET state='stopping'")
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0")
        self.e.intentional_stops.add((self.name, "m1"))  # marked before the stop, while the client still ran
        self.e.launch_failures.put((self.name, "m1", 137, NOW + 5, False))
        self.e.now = lambda: NOW + 5 + self.settle + 1
        self.e._absorb_launch_exits()
        self.e.reap(apply=True)  # confirmed removal drops the intentional mark
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        self.assertNotIn((self.name, "m1"), self.e.intentional_stops)
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)


class LaunchClientIdentity(unittest.TestCase):
    """SIMULATED: a real local shell is the launch client; fake GitHub, fixed clock, no container engine."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # File-backed, so a second connection can read what has been committed.
        self.path = os.path.join(self.tmp, "cipool.db")
        self.e, self.db, self.g, self.sh = make_engine(path=self.path)
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=1)
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        self.marker = os.path.join(self.tmp, "create-started")
        self.names = []

    def dispatch(self, command=None):
        from cipool import machines
        test = self
        command = command or f": > {shlex.quote(test.marker)}; exec sleep 60"

        class Client:
            def start(self, name, _repo, _jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
                test.names.append(name)
                end_client_on_cleanup(test, name)
                # on_exit is passed only when the engine supplies one.
                machines.attached_launch(machines._run, ["sh", "-c", command], "", on_failure=on_failure, name=name,
                                         on_spawn=on_spawn, **({"on_exit": on_exit} if on_exit else {}))
        with mock.patch("cipool.engine.executor_for", return_value=Client()):
            return self.e.dispatch(apply=True)

    def committed_pid(self):
        with contextlib.closing(sqlite3.connect(self.path)) as other:
            return other.execute("SELECT launch_client_pid FROM runners").fetchone()[0]

    def test_the_client_identity_is_durable_when_the_gate_opens(self):
        from cipool import machines
        at_gate = []
        real_popen = machines.subprocess.Popen
        test = self

        class GateProbe:
            """The client's stdin. Reads the committed PID, from a second connection, at the write that opens the gate."""
            def __init__(self, process):
                self.process, self.inner = process, process.stdin

            def write(self, data):
                if data.startswith(machines.GATE_OPEN):
                    at_gate.append((test.committed_pid(), self.process.pid))
                return self.inner.write(data)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __getattr__(self, attr):
                return getattr(self.inner, attr)

        def popen(args, *rest, **kwargs):
            process = real_popen(args, *rest, **kwargs)
            if list(args[:len(machines.LAUNCH_GATE)]) == list(machines.LAUNCH_GATE):
                process.stdin = GateProbe(process)  # only the launch client; process_start's `ps` is left alone
            return process
        with mock.patch.object(machines.subprocess, "Popen", side_effect=popen):
            self.dispatch()
        self.assertEqual(len(at_gate), 1)
        committed, pid = at_gate[0]
        self.assertEqual(committed, pid, "the gate opened before the client identity was committed")

    def test_drain_while_the_identity_is_written_keeps_the_gate_closed(self):
        real = self.e._record_launch_client

        def record_then_drain(name):
            real(name)
            self.e.draining.set()
        with mock.patch.object(self.e, "_record_launch_client", side_effect=record_then_drain):
            plan = self.dispatch()
        self.assertEqual(plan[0]["action"], "wait")
        # Fluffle review of 6f734f6: the client must have exited (and been reaped) before the marker check, so the
        # command cannot still run later; no fixed sleep stands in for that.
        self.wait_for_client_exit()
        self.assertFalse(os.path.exists(self.marker), "the launch command ran after drain began")
        self.assertEqual(self.db.one("SELECT state, never_launched, launch_until FROM runners"),
                         {"state": "stopping", "never_launched": 1, "launch_until": None})
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0, "the worker is not penalized")

    def test_drain_during_the_final_admission_read_keeps_the_gate_closed(self):
        # Fluffle review of 5a79bd9: shutdown begins while the repository row is read, after both drain checks passed.
        real_record, real_one = self.e._record_launch_client, self.db.one
        recorded = []

        def record(name):
            real_record(name)
            recorded.append(name)

        def one(sql, args=()):
            row = real_one(sql, args)
            if recorded and "FROM repos r JOIN owners o" in sql:
                self.e.draining.set()
            return row
        with mock.patch.object(self.e, "_record_launch_client", side_effect=record), \
                mock.patch.object(self.db, "one", side_effect=one):
            plan = self.dispatch()
        self.assertEqual(plan[0]["action"], "wait")
        # Fluffle review of 6f734f6: the client must have exited (and been reaped) before the marker check, so the
        # command cannot still run later; no fixed sleep stands in for that.
        self.wait_for_client_exit()
        self.assertFalse(os.path.exists(self.marker), "the launch command ran after drain began")
        self.assertEqual(self.db.one("SELECT never_launched FROM runners")["never_launched"], 1)

    def test_a_clean_exit_is_recorded_at_its_own_time_and_is_not_a_failure(self):
        from cipool import machines
        # The client stays up until the test releases it, so the monitor thread sees the exit, and the exit's time
        # (NOW + 5) differs from the dispatch time (NOW) that opened the first window.
        release = os.path.join(self.tmp, "release")
        self.dispatch(command=f"while [ ! -e {shlex.quote(release)} ]; do sleep 0.05; done")
        name = self.names[0]
        self.assertTrue(machines.launch_pending(name))
        self.e.now = lambda: NOW + 5
        open(release, "w").close()
        deadline = time.time() + 5
        while machines.launch_pending(name) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(machines.launch_pending(name))
        settle = self.e._launch_settle_s()
        # Much later, an unblock looks for the client. Its exit was at NOW + 5, so the window runs from then.
        self.e.now = lambda: NOW + 100
        self.assertFalse(self.e._client_elsewhere(name))
        self.assertEqual(self.db.one("SELECT launch_client_pid, launch_until FROM runners"),
                         {"launch_client_pid": None, "launch_until": NOW + 5 + settle})
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count, backoff_until FROM machines"),
                         {"fail_count": 0, "backoff_until": 0})

    def test_a_withdrawn_client_does_not_renew_the_launch_window(self):
        """Repeated cleanup must not extend the window while the withdrawn launch client is still running."""
        from cipool import machines
        self.dispatch()
        name = self.names[0]
        self.assertTrue(machines.launch_pending(name))
        self.db.x("UPDATE runners SET state='stopping', stop_reason='withdrawn' WHERE name=?", (name,))
        original = self.db.one("SELECT launch_until FROM runners WHERE name=?", (name,))["launch_until"]
        self.assertEqual(original, NOW + self.e._launch_settle_s())
        self.e.now = lambda: NOW + 200
        self.e.reap(apply=True)
        self.e.now = lambda: NOW + 201
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT launch_until FROM runners WHERE name=?", (name,))["launch_until"],
                         original, "cleanup renewed the withdrawn launch window")
        self.assertTrue(machines.launch_pending(name), "ordinary cleanup does not end the client")
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name=?", (name,))["state"], "stopping")
        # The original window has ended. An operator's forced unblock can now end and reap the hung client; a window
        # renewed by cleanup would still refuse it as a launch in progress.
        self.e.now = lambda: NOW + 300
        message = self.e.unblock(name, force=True)
        self.assertNotIn("launch in progress", message)
        self.assertIn("slot stays reserved", message)
        self.assertFalse(machines.launch_pending(name), "the operator's forced unblock reaped the client")

    def test_the_client_identity_is_committed_before_the_create_starts(self):
        from cipool import machines
        real = self.e._record_launch_client
        seen = []

        def record(name):
            seen.append(os.path.exists(self.marker))
            return real(name)
        with mock.patch.object(self.e, "_record_launch_client", side_effect=record):
            self.dispatch()
        self.assertEqual(seen, [False], "recorded before the launch command ran")
        client = machines._LAUNCH_CLIENTS[self.names[0]][0]
        self.assertEqual(self.db.one("SELECT launch_client_pid FROM runners")["launch_client_pid"], client.pid)
        deadline = time.time() + 5
        while not os.path.exists(self.marker) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.marker), "the launch runs once its identity is committed")

    def test_a_launch_whose_identity_cannot_be_committed_never_starts(self):
        with mock.patch.object(self.e, "_record_launch_client",
                               side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.dispatch()
        self.wait_for_client_exit()
        self.assertFalse(os.path.exists(self.marker), "the client exited without starting the create")

    def wait_for_client_exit(self):
        from cipool import machines
        deadline = time.time() + 5
        while machines.launch_pending(self.names[0]) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(machines.launch_pending(self.names[0]), "the launch client did not exit")

    def gate_probe(self, on_gate):
        """Patch Popen so `on_gate(process)` runs just before the gate line is written to the launch client's stdin."""
        from cipool import machines
        real_popen = machines.subprocess.Popen

        class GateProbe:
            def __init__(self, process):
                self.process, self.inner = process, process.stdin

            def write(self, data):
                if data.startswith(machines.GATE_OPEN):
                    on_gate(self.process)
                return self.inner.write(data)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __getattr__(self, attr):
                return getattr(self.inner, attr)

        def popen(args, *rest, **kwargs):
            process = real_popen(args, *rest, **kwargs)
            if list(args[:len(machines.LAUNCH_GATE)]) == list(machines.LAUNCH_GATE):
                process.stdin = GateProbe(process)  # only the launch client; process_start's `ps` is left alone
            return process
        return mock.patch.object(machines.subprocess, "Popen", side_effect=popen)

    def test_the_committed_start_identity_lets_the_cli_reject_a_reused_pid(self):
        # CodeRabbit question on 29b4be0: is launch_client_start committed with the PID before the gate opens, and does
        # the CLI reject the same PID with a different start? Both are checked against the real writer here.
        from cipool import machines
        at_gate = []

        def read_committed(process):
            with contextlib.closing(sqlite3.connect(self.path)) as other:
                at_gate.append((other.execute("SELECT launch_client_pid, launch_client_start FROM runners").fetchone(),
                                process.pid))
        with self.gate_probe(read_committed):
            self.dispatch()
        (pid, start), client_pid = at_gate[0]
        self.assertEqual(pid, client_pid)
        self.assertIsNotNone(start, "the start identity was not committed before the gate opened")
        self.assertEqual(start, machines.process_start(client_pid))
        # The CLI: another process, so it does not track the client and relies on the committed identity.
        cli = Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW + 10)
        name = self.names[0]
        with mock.patch("cipool.engine.launch_client_pids", return_value=[]):
            self.assertTrue(cli._client_elsewhere(name), "the live client with its own start is the launch client")
            method = start.split(":", 1)[0]
            self.db.x("UPDATE runners SET launch_client_start=?", (method + ":another-start",))
            self.assertFalse(cli._client_elsewhere(name), "the same PID with another start is a reused PID")

    def test_an_exit_after_a_post_gate_error_dates_the_window_and_is_penalized_once(self):
        # Fluffle (both reviews) on 29b4be0: after the gate opened, a launch error made attached_launch stop the client
        # and leave its reap to a thread, which released the pending mark without reporting the exit. A drain after that
        # cleared the client and kept the window from the error (t=0), so cleanup could deregister at t=241 although the
        # client exited at t=50 and its window runs to t=290.
        from cipool import machines
        clock = [NOW]
        self.e.now = lambda: clock[0]
        release = os.path.join(self.tmp, "release")
        real_thread = machines.threading.Thread
        threads = []

        def thread(*args, **kwargs):
            made = real_thread(*args, **kwargs)
            threads.append(made)
            if len(threads) == 1:  # the exit monitor cannot start: a launch error after the gate opened
                def failing_start():
                    # Inject the error only once the client has installed its TERM trap (Popen.wait does not show it).
                    deadline = time.monotonic() + 5
                    while not os.path.exists(ready) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    raise RuntimeError("can't start new thread")
                made.start = mock.Mock(side_effect=failing_start)
            return made
        ready = os.path.join(self.tmp, "trap-ready")
        with mock.patch.object(machines.threading, "Thread", side_effect=thread):
            self.dispatch(command=f"trap '' TERM; touch {shlex.quote(ready)}; "
                                  f"while [ ! -e {shlex.quote(release)} ]; do sleep 0.05; done")
        name = self.names[0]
        self.assertTrue(machines.launch_pending(name), "the client ignores SIGTERM and is still running")
        self.e._absorb_launch_exits()
        settle = self.e._launch_settle_s()
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"], NOW + settle)
        clock[0] = NOW + 50
        open(release, "w").close()  # the client exits at t=50
        self.wait_for_client_exit()
        clock[0] = NOW + settle + 1
        self.e._absorb_launch_exits()
        self.assertEqual(self.db.one("SELECT launch_client_pid, launch_until FROM runners"),
                         {"launch_client_pid": None, "launch_until": NOW + 50 + settle})
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1, "penalized exactly once")

    def test_a_drain_that_begins_before_the_gate_opens_keeps_it_shut(self):
        # Fluffle on 29b4be0: drain set after the last drain check, but before the gate line was written, still let the
        # runtime command start. Here a shutdown begins (Service.stop in another thread) at the moment the gate line is
        # about to be written; it may not complete until the gate is open.
        order = []
        real_set = self.e.draining.set

        def drain_set():
            order.append("drain")
            real_set()
        self.e.draining.set = drain_set
        service = Service(self.e, stop_grace_s=0)

        def stop_now(_process):
            stopper = threading.Thread(target=service.stop, daemon=True)
            stopper.start()
            stopper.join(0.5)  # a drain that can begin now completes well within this
            order.append("gate")
        with self.gate_probe(stop_now):
            self.dispatch()
        deadline = time.time() + 5
        while "drain" not in order and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(order, ["gate", "drain"], "a drain completed after the gate check but before the gate opened")

    def test_a_database_error_before_the_gate_marks_the_runner_never_launched(self):
        # Fluffle review of 6f734f6: the row stayed 'starting' and covered the job although no client could run it.
        with mock.patch.object(self.e, "_record_launch_client",
                               side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.dispatch()
        self.wait_for_client_exit()
        self.assertEqual(self.db.one("SELECT state, never_launched, launch_until FROM runners"),
                         {"state": "stopping", "never_launched": 1, "launch_until": None})
        self.assertNotEqual(self.e.dispatch(apply=False)[0]["action"], "covered")

    def test_a_never_launched_mark_that_cannot_be_written_is_retried_by_the_next_dispatch(self):
        real_one, real_x = self.db.one, self.db.x
        recorded = []
        real_record = self.e._record_launch_client

        def record(name):
            real_record(name)
            recorded.append(name)

        def one(sql, args=()):
            if recorded and "FROM repos r JOIN owners o" in sql:
                raise sqlite3.OperationalError("database is locked")  # the final admission read
            return real_one(sql, args)

        def x(sql, args=()):
            if recorded and "never_launched=1" in sql:
                raise sqlite3.OperationalError("database is locked")
            return real_x(sql, args)
        with mock.patch.object(self.e, "_record_launch_client", side_effect=record), \
                mock.patch.object(self.db, "one", side_effect=one), mock.patch.object(self.db, "x", side_effect=x):
            with self.assertRaises(sqlite3.OperationalError):
                self.dispatch()
        self.wait_for_client_exit()
        self.assertEqual(self.db.one("SELECT state, never_launched FROM runners"),
                         {"state": "starting", "never_launched": 0})
        plan = self.e.dispatch(apply=False)  # the database is back
        self.assertNotEqual(plan[0]["action"], "covered")
        self.assertEqual(self.db.one("SELECT state, never_launched, launch_until FROM runners"),
                         {"state": "stopping", "never_launched": 1, "launch_until": None})
        self.assertFalse(os.path.exists(self.marker), "the client exited without starting the create")

    def test_a_never_launched_mark_that_fails_after_admission_is_withdrawn_is_retried(self):
        # CodeRabbit and Fluffle on bd52b0e: admission was withdrawn (the gate stayed closed), then the never-launched
        # mark itself failed. The name was not queued for retry, so the row stayed 'starting' and covered the job.
        real_x = self.db.x
        recorded = []
        real_record = self.e._record_launch_client

        def record_then_drain(name):
            real_record(name)
            recorded.append(name)
            self.e.draining.set()

        def x(sql, args=()):
            if recorded and "never_launched=1" in sql:
                raise sqlite3.OperationalError("database is locked")
            return real_x(sql, args)
        with mock.patch.object(self.e, "_record_launch_client", side_effect=record_then_drain), \
                mock.patch.object(self.db, "x", side_effect=x):
            with self.assertRaises(sqlite3.OperationalError):
                self.dispatch()
        self.wait_for_client_exit()
        self.assertFalse(os.path.exists(self.marker), "the gate stayed closed")
        self.assertEqual(self.db.one("SELECT state, never_launched FROM runners"),
                         {"state": "starting", "never_launched": 0})
        self.e.draining.clear()
        plan = self.e.dispatch(apply=False)  # the database is back
        self.assertNotEqual(plan[0]["action"], "covered")
        self.assertEqual(self.db.one("SELECT state, never_launched, launch_until FROM runners"),
                         {"state": "stopping", "never_launched": 1, "launch_until": None})
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0, "the worker is not penalized")

    def test_a_client_that_exits_before_the_post_start_renewal_keeps_its_exit_window(self):
        # Fluffle on bd52b0e: the client exited after the queued-exit check and before the renewal, which then set the
        # window from a later time than the exit; exit persistence keeps the later expiry.
        from cipool import machines
        real = self.e._exit_queued

        def exits_after_the_check(name):
            queued = real(name)
            client = machines._LAUNCH_CLIENTS[name][0]
            self.e.now = lambda: NOW + 5
            client.kill()
            deadline = time.monotonic() + 5
            while machines.launch_pending(name) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(machines.launch_pending(name), "the monitor reported the exit")
            self.e.now = lambda: NOW + 10  # the renewal runs later than the exit
            return queued
        with mock.patch.object(self.e, "_exit_queued", side_effect=exits_after_the_check):
            self.dispatch()
        self.e._absorb_launch_exits()
        self.assertEqual(self.db.one("SELECT launch_until FROM runners")["launch_until"],
                         NOW + 5 + self.e._launch_settle_s(), "the window runs from the exit, not the stale renewal")

    def test_a_launch_error_keeps_the_client_identity_until_the_client_is_reaped(self):
        # Fluffle review of 6f734f6: the monitor thread cannot start after the gate opened, so attached_launch only
        # sends SIGTERM and leaves the reap to another thread. That error does not prove the client exited: its recorded
        # PID must stay, or another process (the CLI) could treat the launch as over while the client still runs.
        from cipool import machines
        real_start = threading.Thread.start
        ready = os.path.join(self.tmp, "trap-installed")

        def start(thread):
            if getattr(thread, "_target", None) is not None and thread._target.__name__ == "watch_exit":
                # The client must ignore SIGTERM before the failure sends it, or the test never checks a live client.
                deadline = time.monotonic() + 5
                while not os.path.exists(ready) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(os.path.exists(ready), "the client did not install its TERM trap")
                raise RuntimeError("can't start new thread")
            return real_start(thread)
        with mock.patch.object(threading.Thread, "start", autospec=True, side_effect=start):
            # Outlives the SIGTERM.
            plan = self.dispatch(command=f"trap '' TERM; : > {shlex.quote(ready)}; exec sleep 60")
        self.assertEqual(plan[0]["action"], "failed")
        name = self.names[0]
        client = machines._LAUNCH_CLIENTS[name][0]
        self.assertIsNone(client.poll(), "the client is still running")
        self.e._absorb_launch_exits()
        self.assertEqual(self.committed_pid(), client.pid, "an unconfirmed exit cleared the client identity")
        self.assertTrue(self.e._exit_queued(name), "the failure itself is still queued for the tick")
        # Once the client is ended and reaped, the next check confirms its exit and clears the identity.
        self.assertTrue(machines.terminate_launch(name, wait_s=2))
        self.assertFalse(self.e._client_elsewhere(name))
        self.assertIsNone(self.committed_pid())


class ForcedUnblockAcrossProcesses(unittest.TestCase):
    """SIMULATED, two real processes. This test process is the controller: it holds an attached launch client (a local
    `sleep`). A child Python process is the CLI: it opens the same database file and runs `unblock --force`. Fake
    GitHub and fake shell; no container engine."""

    CLI = ("import copy, json, sys\n"
           "from cipool.db import DB\n"
           "from cipool.engine import DEFAULTS, Engine\n"
           "cfg = copy.deepcopy(DEFAULTS)\n"
           "cfg['placement']['enabled'] = False\n"
           # Every runtime or GitHub call is recorded before it is refused, so one the CLI catches still shows.
           "calls = {'runtime': 0, 'github': 0}\n"
           "def no_runtime(*args, **kwargs):\n"
           "    calls['runtime'] += 1\n"
           "    raise AssertionError('the CLI touched the runtime')\n"
           "class NoGitHub:\n"
           "    def __getattr__(self, attr):\n"
           "        def call(*args, **kwargs):\n"
           "            calls['github'] += 1\n"
           "            raise AssertionError('the CLI called GitHub')\n"
           "        return call\n"
           "e = Engine(DB(sys.argv[1]), gh=NoGitHub(), cfg=cfg, run=no_runtime, now=lambda: float(sys.argv[3]))\n"
           # unblock makes the first observation of the client itself: no probe runs before it (Fluffle, 6f734f6).
           "if sys.argv[4] == 'unblock':\n"
           "    message, elsewhere = e.unblock(sys.argv[2], force=True), None\n"
           "else:\n"
           "    message, elsewhere = None, e._client_elsewhere(sys.argv[2])\n"
           "print(json.dumps([message, elsewhere, calls]))\n")

    def cli(self, path, name, action):
        env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(engine.__file__)))}
        result = subprocess.run([sys.executable, "-c", self.CLI, path, name, str(NOW + 300), action], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        message, elsewhere, calls = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(calls, {"runtime": 0, "github": 0}, "the CLI made no runtime or GitHub call")
        return message, elsewhere

    def test_cli_forced_unblock_keeps_the_slot_while_the_controllers_client_runs(self):
        from cipool import machines
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "cipool.db")
        e, db, g, sh = make_engine(path=path)
        add_repo(db, "alice/app")
        add_machine(db, "m1", slots=1)
        queue_job(g, "alice/app", 1)
        e.collect()
        names = []
        test = self

        class HungClient:
            def start(self, name, _repo, _jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
                names.append(name)
                end_client_on_cleanup(test, name)  # before the client exists, so a failing dispatch still ends it
                machines.attached_launch(machines._run, ["sleep", "60"], "", on_failure=on_failure, name=name,
                                         on_spawn=on_spawn)
        with mock.patch("cipool.engine.executor_for", return_value=HungClient()):
            e.dispatch(apply=True)
        name = names[0]
        client = machines._LAUNCH_CLIENTS[name][0]
        row = db.one("SELECT * FROM runners")
        self.assertEqual((row["launch_client_pid"], row["launch_owner_pid"]), (client.pid, os.getpid()))
        cmds_before = len(sh.cmds)

        # The CLI sees the durable window ended, but the controller's client still runs: it touches nothing.
        message, _ = self.cli(path, name, "unblock")
        self.assertIn("belongs to another process", message)
        # The recovery step when the controller is gone: the group, and the identity checks to run before any signal.
        # The PID check above predates the message, so no standalone signal command is printed (Fluffle, 6f734f6).
        self.assertIn(f"process group {client.pid}", message)
        self.assertIn("docs/DOCKER.md", message)
        self.assertNotIn("kill ", message)
        self.assertTrue(self.cli(path, name, "probe")[1], "a direct probe also sees the client running")
        self.assertEqual(db.one("SELECT state, runner_id IS NOT NULL registered FROM runners"),
                         {"state": "starting", "registered": 1})
        self.assertEqual(g.deleted, [])
        self.assertEqual(sh.cmds[cmds_before:], [])
        self.assertIsNone(client.poll(), "the CLI cannot end a client it does not own")

        # The client exits after the spawn-time window ended; its exit is still only in the controller's queue.
        self.assertTrue(machines.terminate_launch(name, wait_s=5))
        self.assertFalse(e.launch_failures.empty())
        # The CLI sees the client gone with no exit recorded, so it opens the window from what it observed and keeps
        # the registration until that window ends.
        message, _ = self.cli(path, name, "unblock")
        self.assertIn("launch in progress", message)
        self.assertEqual(db.one("SELECT state, runner_id IS NOT NULL registered, launch_until, launch_client_pid "
                                "FROM runners"),
                         {"state": "starting", "registered": 1, "launch_until": NOW + 300 + e._launch_settle_s(),
                          "launch_client_pid": None})
        self.assertEqual(g.deleted, [])


class Config(unittest.TestCase):
    def test_invalid_usage_settings_stop_startup(self):
        from cipool.engine import DEFAULTS
        bad = [("enabled", "yes"), ("uncalibrated_margin", -1), ("uncalibrated_margin", float("nan")),
               ("calibration_max_age_days", 0), ("calibration_max_age_days", -3), ("min_coverage", 0),
               ("min_coverage", 1.2), ("min_coverage", True), ("min_calibration_minutes", "30"),
               ("max_requests_per_cycle", 0), ("max_requests_per_cycle", 2.5), ("max_requests_per_cycle", True),
               ("max_runs_per_cycle", -1), ("rates_usd", {"linux": "cheap"})]
        for key, value in bad:
            with self.subTest(key=key, value=value):
                cfg = json.loads(json.dumps(DEFAULTS))
                cfg["usage"] = {key: value}
                with self.assertRaises(ValueError):
                    Engine(self.memory_db(), gh=object(), cfg=cfg)
        cfg = json.loads(json.dumps(DEFAULTS))
        cfg["usage"] = {"min_coverage": 1, "uncalibrated_margin": 0, "max_requests_per_cycle": 50,
                        "rates_usd": {"linux": "0.006"}}
        Engine(self.memory_db(), gh=object(), cfg=cfg)  # boundary values and a quoted rate are accepted

    def memory_db(self):
        db = DB(":memory:")
        self.addCleanup(db._mem.close)
        return db

    def test_load_config_merges_tables_and_replaces_scalars(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.toml")
            with open(path, "w") as f:
                f.write('stuck_minutes = 3\nfleet_labels = ["self-hosted"]\n[runner]\nuid = 2000\n')
            cfg = load_config(path)
        self.assertEqual(cfg["stuck_minutes"], 3)
        self.assertEqual(cfg["fleet_labels"], ["self-hosted"])
        self.assertEqual(cfg["runner"]["uid"], 2000)
        self.assertEqual(cfg["runner"]["gid"], 1000)  # merged, not replaced
        self.assertEqual(load_config(os.path.join("/nonexistent", "x.toml"))["stuck_minutes"], 15)

    def test_invalid_runner_config_sets_live_blocker(self):
        e, db, *_ = make_engine()
        cfg = json.loads(json.dumps(e.cfg))
        cfg["runner"]["image"] = ""
        blocked = Engine(db, gh=e.gh, cfg=cfg, run=FakeShell(), now=lambda: NOW)
        self.assertTrue(blocked.live_blocker)
        self.assertIsNone(e.live_blocker)

    def test_notify_posts_only_when_configured(self):
        e, *_ = make_engine()
        with mock.patch.object(engine.urllib.request, "build_opener") as build:
            e.notify("k", "key", "nothing")
            build.assert_not_called()
            e.cfg["ntfy_url"] = "https://ntfy.example/topic"
            e.notify("machine-down", "m1", "probe failed")
        self.assertIsInstance(build.call_args.args[0], engine.NoRedirect)
        send = build.return_value.open
        req = send.call_args.args[0]
        send.assert_called_once_with(req, timeout=10)
        self.assertEqual(req.full_url, "https://ntfy.example/topic")
        self.assertEqual(req.data, b"machine-down: probe failed")
        self.assertEqual(req.get_method(), "POST")

    def test_notify_rejects_non_http_destinations_before_opening(self):
        e, *_ = make_engine()
        with mock.patch.object(engine.urllib.request, "build_opener") as build:
            for url in ("file:///example", "data:,example", "https:///topic"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    e.cfg["ntfy_url"] = url
                    e.notify("machine-down", "m1", "probe failed")
            build.assert_not_called()


class Discovery(unittest.TestCase):
    def test_discover_skips_when_discovery_lock_is_held(self):
        e, db, g, _ = make_engine()
        with db.operation("discovery"):
            e.discover()
        self.assertEqual(g.calls, [])

    def test_local_arch_token_kind_errors_and_failed_checks(self):
        e, db, g, sh = make_engine()
        add_machine(db, "box")
        db.x("UPDATE machines SET arch='' WHERE name='box'")
        db.x("INSERT INTO owners(login) VALUES('carol')")
        e.gh.tokens.accounts = lambda: ["alice", "bob", "carol"]
        e.gh.tokens.kind = mock.Mock(side_effect=RuntimeError("source down"))
        e.gh.check_token = lambda login: (401, None) if login == "carol" else (200, None)
        def list_repos(login):
            if login == "bob":
                raise GHError(502, "bad gateway")
            return [{"owner": {"login": "alice"}, "full_name": "alice/app", "name": "app", "private": True}]
        e.gh.list_repos = list_repos
        add_repo(db, "carol/kept")
        e.discover()
        self.assertEqual(db.one("SELECT arch FROM machines WHERE name='box'")["arch"], "x64")
        rows = {r["login"]: r for r in db.q("SELECT * FROM owners")}
        self.assertEqual((rows["alice"]["token_ok"], rows["alice"]["token_kind"]), (1, ""))
        self.assertEqual((rows["carol"]["token_ok"], rows["carol"]["token_note"]), (0, "token check HTTP 401"))
        self.assertIn("repo list failed", rows["bob"]["token_note"])
        self.assertEqual(db.one("SELECT enabled, accessible FROM repos WHERE full_name='alice/app'"),
                         {"enabled": 0, "accessible": 1})
        # a failed token check must not mark that owner's repos inaccessible
        self.assertEqual(db.one("SELECT accessible FROM repos WHERE full_name='carol/kept'")["accessible"], 1)

    def test_repository_owner_type_confirms_org_when_installations_are_unavailable(self):
        e, db, _, _ = make_engine()
        e.cfg["auto_enable_private"] = True
        e.cfg["organization_allowance_minutes"] = 3600
        e.gh.tokens.accounts = lambda: ["org"]
        e.gh.check_token = lambda _login: (200, "")
        e.gh.list_repos = lambda _login: [
            {"owner": {"login": "org", "type": []}, "full_name": "org/malformed",
             "name": "malformed", "private": True, "id": 82, "archived": False},
            {"owner": {"login": "org", "type": "Organization"},
             "full_name": "org/private", "name": "private", "private": True,
             "id": 81, "archived": False,
        }]

        e.discover()

        self.assertEqual(db.one("SELECT account_type FROM owners WHERE login='org'")["account_type"], "organization")
        self.assertEqual(db.one("SELECT allowance_minutes FROM owners WHERE login='org'")["allowance_minutes"], 3600)
        self.assertEqual(db.one("SELECT enabled FROM repos WHERE full_name='org/private'")["enabled"], 0)
        db.x("UPDATE repos SET enabled=1 WHERE full_name='org/private'")
        from cipool.access import candidates
        self.assertEqual(candidates(db, "main-user")["repositories"][0]["roles"], ["read", "write"])

    def test_discovery_initializes_late_organization_allowance_unless_edited(self):
        from cipool.server import apply_change

        for edited in (False, True):
            with self.subTest(edited=edited):
                e, db, _, _ = make_engine()
                e.cfg["organization_allowance_minutes"] = 500
                e.gh.tokens.accounts = lambda: ["org"]
                e.gh.check_token = lambda _login: (200, "")
                e.gh.list_repos = mock.Mock(side_effect=GHError(502))
                e.discover()
                if edited:
                    self.assertIsNone(apply_change(db, "owner", {"login": "org", "allowance_minutes": 2000}))
                e.gh.list_repos = lambda _login: [{
                    "owner": {"login": "org", "type": "Organization"},
                    "full_name": "org/private", "name": "private", "private": True,
                }]
                e.discover()
                self.assertEqual(db.one("SELECT allowance_minutes, allowance_pending FROM owners WHERE login='org'"),
                                 {"allowance_minutes": 2000 if edited else 500, "allowance_pending": 0})


class TokenFailureReasons(unittest.TestCase):
    """SIMULATED: a fake token source and GitHub transport drive the real GH.check_token and Engine._discover."""

    def discover_note(self, kind, transport):
        from cipool.github import GH
        e, db, g, _ = make_engine()

        class Tokens:
            refused = {}

            def accounts(self): return ["dana"]
            def kind(self, owner, purpose="repo"): return kind
            def resolve(self, owner, purpose="repo"): return (kind, None if kind == "app-unavailable" else "tok")
            def token(self, owner, purpose="repo"): return self.resolve(owner, purpose)[1]

        e.gh = GH(Tokens(), transport)
        e.discover()
        return db.one("SELECT token_ok, token_note FROM owners WHERE login='dana'")

    def test_missing_app_credential_and_connection_failure_show_different_reasons(self):
        def down(method, url, headers, body):
            raise GHError(0, "GitHub connection failed")

        sent = []

        def never(method, url, headers, body):
            sent.append(url)
            raise AssertionError("no request may be sent without a credential")

        app = self.discover_note("app-unavailable", never)
        net = self.discover_note("pat", down)
        self.assertEqual(sent, [])  # no fallback to a gh login or any other credential
        self.assertEqual(app["token_ok"], 0)
        self.assertEqual(net, {"token_ok": 0, "token_note": "token check HTTP 0"})
        self.assertIn("GitHub App credential unavailable", app["token_note"])
        self.assertNotEqual(app["token_note"], net["token_note"])
        # The note is the fixed App message and nothing else: no token, key or path.
        self.assertEqual(app["token_note"],
                         "token check failed: GitHub App credential unavailable; "
                         "verify the App installation and permissions")


class RemoveWorker(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine()
        add_repo(self.db, "alice/app")
        add_machine(self.db, "box", enabled=0)
        self.db.x("INSERT INTO machine_heartbeats(machine, ts, ok) VALUES('box', 1, 1)")
        self.db.raise_alert("machine-down", "box", "box: down")

    def kept(self):
        return tuple(self.db.one(sql)["n"] for sql in (
            "SELECT COUNT(*) n FROM machines", "SELECT COUNT(*) n FROM machine_heartbeats",
            "SELECT COUNT(*) n FROM alerts WHERE resolved_at IS NULL"))

    def test_a_failed_cleanup_keeps_the_worker_for_a_retry(self):
        self.db.x("""CREATE TRIGGER refuse BEFORE DELETE ON machine_heartbeats
                     BEGIN SELECT RAISE(ABORT, 'disk error'); END""")
        with self.assertRaises(sqlite3.Error):
            self.e.remove_worker("box")
        self.assertEqual(self.kept(), (1, 1, 1))
        self.db.x("DROP TRIGGER refuse")
        self.e.remove_worker("box")
        self.assertEqual(self.kept(), (0, 0, 0))

    def test_removal_waits_for_a_tick_and_sees_the_runner_it_records(self):
        with mock.patch.object(engine, "REMOVE_WAIT_S", 0), self.db.operation("dispatch"):
            with self.assertRaisesRegex(ValueError, "still running"):
                self.e.remove_worker("box")
        errors = []

        def remove():
            try:
                self.e.remove_worker("box")
            except ValueError as error:
                errors.append(str(error))
        with self.db.operation("dispatch"):
            thread = threading.Thread(target=remove)
            thread.start()
            self.db.x("INSERT INTO runners(name, machine, state) VALUES('found', 'box', 'orphan')")
        thread.join(5)
        self.assertEqual(len(errors), 1)
        self.assertIn("wait for its runners", errors[0])
        self.assertEqual(self.kept(), (1, 1, 1))

    def test_a_worker_enabled_or_reserved_after_the_checks_is_kept(self):
        from cipool import machine_history

        real = machine_history.read
        changes = ("UPDATE machines SET enabled=1", "INSERT INTO runners(name,machine,state) VALUES('r','box','starting')")
        for change in changes:
            with self.subTest(change=change):
                def read(c, name):
                    row = real(c, name)
                    if name == "box":
                        c.execute(change)  # lands inside the removal transaction, after the before-read
                    return row

                with mock.patch.object(machine_history, "read", side_effect=read), self.assertRaises(ValueError):
                    self.e.remove_worker("box")
                self.assertEqual(self.kept(), (1, 1, 1))
                self.db.x("UPDATE machines SET enabled=0")


class Collection(unittest.TestCase):
    def test_stale_run_records_completed_state(self):
        e, db, g, _ = make_engine()
        add_repo(db, "alice/app")
        queue_job(g, "alice/app", 7)
        e.collect()
        g.runs_["alice/app"] = []
        g.jobs_[7] = [{"id": 7, "status": "completed", "conclusion": "success", "labels": ["self-hosted", "fleet"]},
                      {"id": 8, "status": "in_progress", "labels": []}]
        e.collect()
        self.assertEqual(db.one("SELECT status, conclusion FROM jobs WHERE id=7"), {"status": "completed", "conclusion": "success"})
        self.assertIsNone(db.one("SELECT 1 FROM jobs WHERE id=8"))

    def test_a_malformed_job_entry_fails_only_its_repositorys_poll(self):
        e, db, g, _ = make_engine()
        add_repo(db, "alice/app")
        add_repo(db, "bob/lib")
        queue_job(g, "alice/app", 7)
        queue_job(g, "bob/lib", 8)
        g.jobs_[7] = ["not a job"]
        e.collect()
        self.assertEqual(e.errors, {"alice/app": 0})
        self.assertIsNotNone(db.one("SELECT 1 FROM jobs WHERE id=8"))

    def test_a_finished_job_still_reported_in_progress_leaves_the_queue(self):
        """GitHub kept `in_progress` on jobs with a conclusion and an end time after their run completed."""
        for source in ("run listing", "single job"):
            with self.subTest(source=source):
                e, db, g, _ = make_engine()
                add_repo(db, "alice/app")
                queue_job(g, "alice/app", 7)
                e.collect()
                ended = dict(g.jobs_[7][0], status="in_progress", conclusion="success", completed_at="2026-12-01T00:01:00Z")
                g.runs_["alice/app"] = []
                g.jobs_[7] = [ended] if source == "run listing" else []
                g.replaced_jobs[7] = ended
                e.now = lambda: NOW + 15
                e.collect()
                if source == "single job":
                    e.settle_replaced_jobs()
                self.assertEqual(db.one("SELECT status, conclusion FROM jobs WHERE id=7"),
                                 {"status": "completed", "conclusion": "success"})

    def test_poll_failure_alerts_except_rate_limit(self):
        e, db, g, _ = make_engine(live=False)
        add_repo(db, "alice/app")
        add_repo(db, "bob/lib")
        def runs(owner, repo, status):
            raise GHError(429) if owner == "alice" else ValueError("bad payload")
        e.gh.runs = runs
        e.collect()
        self.assertEqual(e.errors, {"alice/app": 429, "bob/lib": 0})
        alerts = {r["key"] for r in db.q("SELECT key FROM alerts WHERE kind='poll-failed' AND resolved_at IS NULL")}
        self.assertEqual(alerts, {"bob/lib"})
        # jobs_checked_at stays cleared so stale demand is never dispatched
        self.assertIsNone(db.one("SELECT jobs_checked_at FROM repos WHERE full_name='bob/lib'")["jobs_checked_at"])


class Reconcile(unittest.TestCase):
    def test_backoff_skips_probe(self):
        e, db, _, sh = make_engine()
        add_machine(db, "m1")
        db.x("UPDATE machines SET backoff_until=? WHERE name='m1'", (NOW + 60,))
        e.reconcile_machines()
        self.assertEqual(sh.cmds, [])

    def offline_worker(self, **machine):
        """An engine with one unreachable worker, and passes that move the clock on before each reconcile."""
        e, db, _, sh = make_engine()
        clock, sent = [NOW], []
        e.now = lambda: clock[0]
        e.notify = lambda *alert: sent.append(alert)
        add_machine(db, "m1", online=0, kind="ssh", **machine)

        def after(seconds):
            clock[0] += seconds
            e.reconcile_machines()
            return [r["key"] for r in db.q("SELECT key FROM alerts WHERE kind='worker-offline' AND resolved_at IS NULL")]
        return db, sh, sent, after

    def test_an_always_on_worker_that_stays_offline_alerts_once(self):
        db, sh, sent, after = self.offline_worker()
        self.assertEqual(after(0), [])
        self.assertEqual(after(299), [])
        self.assertEqual(after(1), ["m1"])
        self.assertEqual(after(60), ["m1"])
        self.assertEqual([s[:2] for s in sent], [("worker-offline", "m1")])
        self.assertIn("not reachable through Tailscale", sent[0][2])
        self.assertEqual(sh.cmds, [])  # still never probed

    def test_only_time_seen_away_counts_as_offline(self):
        # Back for a while, disabled meanwhile, or failing its probes while still connected: each starts the count again.
        for change, undo in (("online=1", "online=0"), ("enabled=0", "enabled=1"),
                             ("online=1, backoff_until=1e12", "online=0, backoff_until=0")):
            with self.subTest(change):
                db, _, _, after = self.offline_worker()
                after(0)
                db.x(f"UPDATE machines SET {change}")
                self.assertEqual(after(7200), [])
                db.x(f"UPDATE machines SET {undo}")
                self.assertEqual([after(15), after(299), after(1)], [[], [], ["m1"]])

    def test_an_open_offline_alert_survives_a_restart_and_a_new_one_starts_the_count_again(self):
        e, db, _, _ = make_engine()
        clock, sent = [NOW], []
        add_machine(db, "m1", online=0, kind="ssh")

        def restarted():
            e.away_since = {}
            e.now, e.notify = lambda: clock[0], lambda *alert: sent.append(alert)
        restarted()
        for seconds in (0, 60):
            clock[0] += seconds
            e.reconcile_machines()
        restarted()
        clock[0] += 600
        e.reconcile_machines()
        self.assertEqual(sent, [])
        clock[0] += 300
        e.reconcile_machines()
        restarted()
        e.reconcile_machines()
        self.assertEqual(len(sent), 1)
        self.assertTrue(db.one("SELECT 1 FROM alerts WHERE kind='worker-offline' AND resolved_at IS NULL"))

    def test_an_untagged_peer_raises_no_offline_alert(self):
        # Placement skips it anyway, so "until it is back" would be untrue.
        e, db, _, _ = make_engine()
        e.worker_tags = ["tag:cipool-worker"]
        add_machine(db, "m1", online=0, kind="ssh")
        db.x("UPDATE machines SET node_id='n1', tags='[]'")
        for at in (NOW, NOW + 600):
            e.now = lambda at=at: at
            e.reconcile_machines()
        self.assertIsNone(db.one("SELECT 1 FROM alerts"))

    def test_a_pause_between_two_passes_starts_the_offline_time_again(self):
        def pause(db):
            for enabled in (0, 1):
                machine_history.mutate(db, "m1", "test", lambda c, on=enabled: c.execute(
                    "UPDATE machines SET enabled=? WHERE name='m1'", (on,)).rowcount)
        db, _, sent, after = self.offline_worker()
        self.assertEqual([after(0), after(299)], [[], []])
        pause(db)
        self.assertEqual([after(15), after(299), after(1)], [[], [], ["m1"]])
        pause(db)  # an open alert closes, and opens again only after the full time
        self.assertEqual([after(15), after(299), after(1)], [[], [], ["m1"]])
        self.assertEqual(len(sent), 2)

    def test_a_return_between_two_passes_starts_the_offline_time_again(self):
        db, _, sent, after = self.offline_worker()
        self.assertEqual([after(0), after(285)], [[], []])
        db.x("UPDATE machines SET last_seen=?", (NOW + 295,))  # the inventory saw it back, then away again
        self.assertEqual([after(15), after(299), after(1)], [[], [], ["m1"]])
        db.x("UPDATE machines SET last_seen=?", (NOW + 601,))
        self.assertEqual(after(15), [])
        self.assertEqual(len(sent), 1)

    def test_nothing_that_changes_while_one_worker_is_notified_raises_a_false_alert(self):
        def pause(db, name):
            for enabled in (0, 1):
                machine_history.mutate(db, name, "test", lambda c, on=enabled: c.execute(
                    "UPDATE machines SET enabled=? WHERE name=?", (on, name)).rowcount)
        for change in (lambda db, name: db.x("UPDATE machines SET online=1, last_seen=? WHERE name=?", (NOW + 301, name)),
                       lambda db, name: db.x("UPDATE machines SET tags='[]' WHERE name=?", (name,)), pause):
            e, db, _, _ = make_engine()
            e.worker_tags = ["tag:cipool-worker"]
            sent, clock = [], [NOW]

            def notify(_kind, key, _detail, db=db, sent=sent, change=change):  # slow: the other changes before it ends
                if not sent:
                    change(db, "m1" if key == "m2" else "m2")
                sent.append(key)
            e.notify, e.now = notify, lambda clock=clock: clock[0]
            for name in ("m1", "m2"):
                add_machine(db, name, online=0, kind="ssh")
            db.x("UPDATE machines SET node_id=name, tags='[\"tag:cipool-worker\"]'")
            for seconds in (0, 300, 15, 15):
                clock[0] += seconds
                e.reconcile_machines()
            self.assertEqual(len(sent), 1)

    def test_every_worker_that_stays_away_is_reported(self):
        e, db, _, _ = make_engine()
        for name in ("m1", "m2", "m3"):
            add_machine(db, name, online=0, kind="ssh")
        for at in (NOW, NOW + 300, NOW + 315, NOW + 330):
            e.now = lambda at=at: at
            e.reconcile_machines()
        self.assertEqual(db.one("SELECT COUNT(*) n FROM alerts WHERE kind='worker-offline' AND resolved_at IS NULL")["n"], 3)

    def test_inventory_refreshes_do_not_reset_the_offline_time(self):
        e, db, _, _ = make_engine()
        peer = {"HostName": "m1", "DNSName": "m1.example.ts.net.", "OS": "linux", "ID": "n1", "Online": True, "TailscaleIPs": ["192.0.2.1"]}
        status = {"BackendState": "Running", "Self": {"HostName": "c", "DNSName": "c.example.ts.net.", "OS": "linux", "ID": "n0"},
                  "Peer": {"k": peer}}

        def tick(at):  # the inventory is read before every pass, as in Engine.tick
            e.now = lambda: at
            with mock.patch("cipool.machines.time.time", return_value=at):
                sync_machines(db, lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=json.dumps(status), stderr=""), self_worker=False)
            e._check_offline({})
            return bool(db.one("SELECT 1 FROM alerts WHERE kind='worker-offline' AND resolved_at IS NULL"))
        tick(NOW - 60)
        db.x("UPDATE machines SET enabled=1, slots=1, class='always_on' WHERE name='m1'")
        peer["Online"] = False
        self.assertEqual([tick(NOW + 15 * i) for i in range(20)], [False] * 20)
        self.assertTrue(tick(NOW + 300))
        peer["Online"] = True
        self.assertFalse(tick(NOW + 315))

    def test_the_offline_alert_closes_when_it_no_longer_applies(self):
        for change in ("UPDATE machines SET online=1", "UPDATE machines SET enabled=0",
                       "UPDATE machines SET class='opportunistic'", "DELETE FROM machines"):
            with self.subTest(change):
                db, _, _, after = self.offline_worker()
                after(0)
                self.assertEqual(after(300), ["m1"])
                db.x(change)
                self.assertEqual(after(15), [])

    def test_a_configured_worker_that_left_the_config_raises_no_offline_alert(self):
        for kind in ("static-ssh", "kubernetes"):
            for online in (0, 1):
                with self.subTest(kind=kind, online=online):
                    db, _, sent, after = self.offline_worker()
                    db.x("UPDATE machines SET kind=?, online=?", (kind, online))
                    self.assertEqual([after(200) for _ in range(5)], [[]] * 5)
                    self.assertEqual([s for s in sent if s[0] == "worker-offline"], [])

    def test_a_worker_that_returns_during_the_pass_raises_no_offline_alert(self):
        db, _, sent, after = self.offline_worker()
        after(0)
        # The inventory sync runs on another thread: here it lands after the pass has read the workers.
        with mock.patch("cipool.engine.Engine._heartbeat", lambda *_: db.x("UPDATE machines SET online=1")):
            self.assertEqual(after(300), [])
        self.assertEqual(sent, [])

    def test_workers_that_may_be_away_raise_no_offline_alert(self):
        for machine in ({"cls": "opportunistic"}, {"enabled": 0}):
            with self.subTest(machine):
                db, _, _, after = self.offline_worker(**machine)
                db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at)
                        VALUES('r1','m1','alice/app','busy',?)""", (NOW,))
                after(0)
                self.assertEqual(after(3600), [])

    def test_probe_failure_backoff_and_alert_threshold(self):
        sh = ScriptShell(); sh.ping_fail = True
        e, db, *_ = engine_with(sh)
        add_machine(db, "m1")
        db.x("UPDATE machines SET fail_count=2 WHERE name='m1'")
        e.reconcile_machines()
        m = db.one("SELECT * FROM machines WHERE name='m1'")
        self.assertEqual((m["fail_count"], m["online"], m["backoff_until"]), (3, 1, NOW + 120))
        self.assertTrue(db.one("SELECT 1 FROM alerts WHERE kind='machine-down' AND key='m1'"))

    def test_probe_failure_below_threshold_no_alert(self):
        sh = ScriptShell(); sh.list_fail = True
        e, db, *_ = engine_with(sh)
        add_machine(db, "m1")
        e.reconcile_machines()
        self.assertEqual(db.one("SELECT fail_count FROM machines")["fail_count"], 1)
        self.assertIsNone(db.one("SELECT 1 FROM alerts"))

    def test_gone_container_revived_as_orphan_and_capacity_sampled(self):
        sh = ScriptShell(); sh.sample = LINUX_SAMPLE
        e, db, *_ = engine_with(sh)
        add_machine(db, "m1")
        sh.containers.update({"cipool-m1-a", "cipool-m1-b", "cipool-m1-busy"})
        db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-m1-busy','m1','alice/app','busy',?)", (NOW - 999,))
        db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-m1-a','m1','alice/app','gone',?)", (NOW - 999,))
        db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-m1-new','m1','alice/app','idle',?)", (NOW - 5,))
        e.reconcile_machines()
        states = {r["name"]: r["state"] for r in db.q("SELECT name,state FROM runners")}
        self.assertEqual(states, {"cipool-m1-a": "orphan", "cipool-m1-b": "orphan", "cipool-m1-new": "idle", "cipool-m1-busy": "busy"})
        m = db.one("SELECT * FROM machines WHERE name='m1'")
        self.assertEqual((m["cpu_cores"], m["ram_total_mib"], m["ram_available_mib"], m["capacity_checked_at"]),
                         (8, 16384, 8192, NOW))

    def test_capacity_probe_error_leaves_old_reading(self):
        sh = ScriptShell(); sh.capacity_raise = True
        e, db, *_ = engine_with(sh)
        add_machine(db, "m1")
        e.reconcile_machines()
        m = db.one("SELECT * FROM machines")
        self.assertIsNone(m["capacity_checked_at"])
        self.assertEqual(m["fail_count"], 0)


class SpawnAndReap(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1")

    def test_spawn_aborts_when_live_mode_drops_after_repo_check(self):
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        answers = iter([True, False])
        plan = self.e.dispatch(apply=True, can_apply=lambda: next(answers))
        self.assertEqual(plan[0]["action"], "wait")
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])
        self.assertEqual(docker_runs(self.sh), [])
        self.assertFalse(any("generate-jitconfig" in p for _, p in self.g.calls))

    def test_reap_does_nothing_in_dry_run(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','stopping',?)", (NOW,))
        self.e.reap(apply=False)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.assertEqual(self.sh.cmds, [])

    def test_reap_stops_when_live_mode_drops(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','stopping',?)", (NOW,))
        self.e.reap(apply=True, can_apply=lambda: False)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_expired_busy_runner_is_force_cleaned_at_persisted_deadline(self):
        self.e.cfg["runner"]["max_job_seconds"] = 60
        deadline = NOW + 60
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('r1','m1','alice/app','busy',?,?,?)""", (NOW - 10, NOW, deadline))
        self.e.now = lambda: deadline
        self.g.runners_["alice/app"] = [{"name": "r1", "id": 5, "busy": True, "status": "online"}]
        self.sh.containers.add("r1")
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "gone")
        self.assertNotIn("r1", self.sh.containers)
        self.assertIn("/repos/alice/app/actions/runners/5", self.g.deleted)

    def test_expired_runner_is_stopped_before_unavailable_github_lookup(self):
        deadline = NOW + 60
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('r1','m1','alice/app','busy',?,?,?)""", (NOW - 10, NOW, deadline))
        self.e.now = lambda: deadline
        self.sh.containers.add("r1")

        def unavailable(*args):
            raise GHError(503, "unavailable")

        self.e.gh.runners = unavailable
        self.e.reap(apply=True)
        self.assertNotIn("r1", self.sh.containers)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "stopping")

    def test_expired_offline_runner_does_not_cover_another_queued_job(self):
        add_machine(self.db, "offline", online=0)
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('old','offline','alice/app','stopping',?,?,?)""", (NOW - 200, NOW - 100, NOW - 1))
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["action"], "spawn")
        self.assertEqual(plan[0]["machine"], "m1")

    def test_completed_runner_on_unavailable_worker_does_not_cover_queued_job(self):
        add_machine(self.db, "offline", online=0)
        # Its job completed, so collection cleared both timestamps; reconciliation then marked it stopping.
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,labels)
                      VALUES('done','offline','alice/app','stopping',?,'["self-hosted","fleet"]')""", (NOW - 200,))
        self.db.x("""INSERT INTO jobs(id,run_id,repo,status,conclusion,runner_name,labels,created_at)
                      VALUES(50,50,'alice/app','completed','success','done','["self-hosted","fleet"]',?)""", (NOW - 300,))
        # A launch that never received a job, and whose registration is not deleted, is still unresolved and keeps
        # covering demand.
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,labels,runner_id)
                      VALUES('pending','offline','alice/app','stopping',?,'["self-hosted","fleet"]',7)""", (NOW - 200,))
        queue_job(self.g, "alice/app", 1, created=NOW - 60)
        queue_job(self.g, "alice/app", 2, created=NOW - 30)
        self.e.collect()
        plan = {p["job_id"]: p for p in self.e.dispatch(apply=False)}
        self.assertEqual([p["action"] for p in plan.values()].count("covered"), 1)
        spawned = [p for p in plan.values() if p["action"] == "spawn"]
        self.assertEqual([p["machine"] for p in spawned], ["m1"])

    def test_runner_timing_updates_are_scoped_to_the_repository(self):
        self.e.cfg["runner"]["max_job_seconds"] = 60
        add_repo(self.db, "bob/lib")
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('r1','m1','alice/app','busy',?,?,?)""", (NOW - 20, NOW - 10, NOW + 50))
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r2','m1','alice/app','busy',?)",
                  (NOW - 20,))
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 5))
        self.g.runs_["bob/lib"] = [{"id": 7, "status": "in_progress", "name": "CI", "event": "push",
                                    "head_repository": {"full_name": "bob/lib"}}]
        # Another repository reports runners with the same names: one finished, one started.
        self.g.jobs_[7] = [
            {"id": 71, "name": "a", "status": "completed", "conclusion": "success", "labels": [],
             "runner_name": "r1", "created_at": started, "started_at": started, "completed_at": started,
             "html_url": "u"},
            {"id": 72, "name": "b", "status": "in_progress", "labels": [], "runner_name": "r2",
             "created_at": started, "started_at": started, "html_url": "u"}]
        self.e.collect()
        self.assertEqual(self.db.one("SELECT job_started_at, deadline_at FROM runners WHERE name='r1'"),
                         {"job_started_at": NOW - 10, "deadline_at": NOW + 50})
        self.assertEqual(self.db.one("SELECT job_started_at, deadline_at FROM runners WHERE name='r2'"),
                         {"job_started_at": None, "deadline_at": None})

    def test_expired_runner_on_unreachable_worker_is_explicitly_blocked(self):
        add_machine(self.db, "offline", online=0)
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,deadline_at)
                      VALUES('r1','offline','alice/app','busy',?,?)""", (NOW - 10, NOW - 1))
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "stopping")
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='job-deadline' AND key='r1'")
        self.assertIn("cleanup is unconfirmed", alert["detail"])

    def test_expired_alert_clears_when_cleanup_confirms_after_job_finished(self):
        add_machine(self.db, "offline", online=0)
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('r1','offline','alice/app','busy',?,?,?)""", (NOW - 10, NOW - 9, NOW - 1))
        self.e.reap(apply=True)
        self.assertIsNotNone(self.db.one("SELECT 1 FROM alerts WHERE kind='job-deadline' AND key='r1' AND resolved_at IS NULL"))
        # The job finished while the worker was unreachable: its deadline is cleared, and access returns.
        self.db.x("UPDATE runners SET deadline_at=NULL WHERE name='r1'")
        self.db.x("UPDATE machines SET online=1 WHERE name='offline'")
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "gone")
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='job-deadline' AND key='r1' AND resolved_at IS NULL"))

    def test_forced_stop_exit_after_confirmed_removal_does_not_back_off_worker(self):
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0 WHERE name='m1'")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('gone1','m1','alice/app','gone',?)", (NOW,))
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('pending1','m1','alice/app','starting',?)", (NOW,))
        # docker rm -f kills the attached docker run, so its monitor reports a nonzero exit after removal. The stop
        # marked that exit intentional first, while the client still ran (_stop_runner_container).
        self.e.intentional_stops.add(("gone1", "m1"))
        self.e.launch_failures.put(("gone1", "m1"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='gone1'")["state"], "gone")
        self.assertEqual(self.db.one("SELECT fail_count, backoff_until FROM machines WHERE name='m1'"),
                         {"fail_count": 0, "backoff_until": 0})
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed' AND key='m1'"))
        # An unresolved launch still stops the runner and backs the worker off.
        self.e.launch_failures.put(("pending1", "m1"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='pending1'")["state"], "stopping")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 1)

    def test_cleanup_does_not_mark_gone_when_container_appears_after_stop_saw_none(self):
        """Order matters: pending is read first, then the runtime. A client that exits between them has already
        created its container, so the later runtime read sees it."""
        from cipool.machines import _mark_pending, launch_pending
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','stopping',?)", (NOW,))
        _mark_pending("r1", 1)
        original_run = self.e.run

        def run(command, **kwargs):
            result = original_run(command, **kwargs)
            if "docker rm" in " ".join(command):
                # The stop found no container. Now the launch creates it and its client exits.
                self.sh.containers.add("r1")
                _mark_pending("r1", -1)
            return result

        self.e.run = run
        try:
            m = self.db.one("SELECT * FROM machines WHERE name='m1'")
            row = self.db.one("SELECT * FROM runners WHERE name='r1'")
            # While the launch client is attached, cleanup makes no runtime or GitHub call at all.
            commands = len(self.sh.cmds)
            self.assertFalse(self.e._cleanup_runner(row, m))
            self.assertEqual(len(self.sh.cmds), commands, "no runtime command while the launch is attached")
            self.assertTrue(launch_pending("r1"))
            # The client returns. Its container appears while the next pass's stop runs: that pass must not confirm.
            _mark_pending("r1", -1)

            def late_container(command, **kwargs):
                result = original_run(command, **kwargs)
                if "docker rm" in " ".join(command):
                    self.sh.containers.add("r1")
                return result
            self.e.run = late_container
            self.assertFalse(self.e._cleanup_runner(row, m))
            self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "stopping")
            # A later pass removes the container, then confirms it is gone.
            self.e.run = original_run
            self.assertTrue(self.e._cleanup_runner(self.db.one("SELECT * FROM runners WHERE name='r1'"), m))
            self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "gone")
        finally:
            from cipool import machines
            machines._PENDING_LAUNCHES.pop("r1", None)

    def test_forced_stop_exit_while_deregistration_is_blocked_does_not_penalize_the_worker(self):
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0 WHERE name='m1'")
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('r1','m1','alice/app','busy',?,?,?)""", (NOW - 100, NOW - 90, NOW - 1))
        self.sh.containers.add("r1")

        def runners(owner, repo):
            raise GHError(502, "bad gateway")

        self.e.gh.runners = runners
        self.e.reap(apply=True)
        self.assertNotIn("r1", self.sh.containers)  # the forced stop succeeded
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "stopping")  # still reserved
        # The stopped client now exits nonzero.
        self.e.launch_failures.put(("r1", "m1"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count, backoff_until FROM machines WHERE name='m1'"),
                         {"fail_count": 0, "backoff_until": 0})
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed' AND key='m1'"))
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "stopping")
        # An exit with no stop before it is still a launch failure.
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r2','m1','alice/app','starting',?)", (NOW,))
        self.e.launch_failures.put(("r2", "m1"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 1)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r2'")["state"], "stopping")
        self.assertIsNotNone(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed' AND key='m1'"))

    def test_failed_stop_does_not_hide_a_later_client_exit(self):
        self.db.x("UPDATE machines SET fail_count=0, backoff_until=0 WHERE name='m1'")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','stopping',?)", (NOW,))
        original_run = self.e.run
        self.e.run = lambda command, **kw: (SimpleNamespace(returncode=1, stdout="r1", stderr="busy")
                                            if "docker rm" in " ".join(command) or "docker ps" in " ".join(command)
                                            else original_run(command, **kw))
        m = self.db.one("SELECT * FROM machines WHERE name='m1'")
        with self.assertRaises(RuntimeError):
            self.e._cleanup_runner(self.db.one("SELECT * FROM runners WHERE name='r1'"), m)
        self.assertNotIn(("r1", "m1"), self.e.intentional_stops)
        self.e.run = original_run  # the runtime now shows the container absent
        self.e.launch_failures.put(("r1", "m1"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='m1'")["fail_count"], 1)

    def test_job_started_before_repo_disable_still_sets_runner_deadline(self):
        self.e.cfg["runner"]["max_job_seconds"] = 60
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='alice/app'")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','busy',?)", (NOW - 20,))
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 10))
        self.g.runs_["alice/app"] = [{"id": 9, "status": "in_progress", "name": "CI", "event": "push",
                                      "head_repository": {"full_name": "alice/app"}}]
        self.g.jobs_[9] = [{"id": 9, "name": "job9", "status": "in_progress", "labels": [], "runner_name": "r1",
                            "created_at": started, "started_at": started, "html_url": "u"}]
        self.e.collect()
        row = self.db.one("SELECT job_started_at, deadline_at FROM runners WHERE name='r1'")
        self.assertEqual(row["deadline_at"], NOW - 10 + 60)
        self.assertEqual(row["job_started_at"], NOW - 10)
        # Admission stays closed: the disabled repo's queued work is not dispatched.
        queue_job(self.g, "alice/app", 1)
        self.e.collect()
        self.assertEqual(self.e.dispatch(apply=False), [])

    def test_persisted_deadline_survives_database_reopen(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.sqlite")
            db = DB(path)
            db.x("INSERT INTO machines(name,kind,host,enabled,slots,online) VALUES('m1','local','m1',1,1,1)")
            db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                    VALUES('r1','m1','alice/app','busy',?,?,?)""", (NOW - 10, NOW, NOW + 60))
            db = DB(path)
            row = db.one("SELECT state,job_started_at,deadline_at FROM runners WHERE name='r1'")
            self.assertEqual(row["state"], "busy")
            self.assertEqual(row["deadline_at"], NOW + 60)
            db.put("apply", "1")
            restarted = Engine(db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW + 60)
            restarted.reap(apply=True)
            self.assertEqual(db.one("SELECT state FROM runners WHERE name='r1'")["state"], "gone")

    def test_normal_drain_leaves_unexpired_job_running(self):
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,job_started_at,deadline_at)
                      VALUES('r1','m1','alice/app','busy',?,?,?)""", (NOW - 30, NOW - 10, NOW + 50))
        self.e.now = lambda: NOW + 10
        self.e.draining.set()
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='r1'")["state"], "busy")
        self.assertEqual(self.sh.cmds, [])

    def test_reap_admits_no_cleanup_write_when_shutdown_starts_during_runner_lookup(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','stopping',?)", (NOW,))

        def runners(owner, repo):
            self.e.draining.set()
            return [{"name": "r1", "id": 5, "busy": False}]

        self.e.gh.runners = runners
        self.e.reap(apply=True)
        # A read-only runtime listing may happen before the runners callback sets draining; the cleanup writes
        # (GitHub deregistration and container removal) must not.
        self.assertEqual(self.g.deleted, [])
        self.assertEqual([c for c in self.sh.cmds if "rm" in " ".join(c).split()], [])
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_reap_rechecks_github_after_runtime_reconciliation(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('r1','m1','alice/app','stopping',?)", (NOW,))
        original_run = self.e.run
        runtime_seen = []

        def run(command, **kwargs):
            result = original_run(command, **kwargs)
            if "docker ps" in " ".join(command):
                runtime_seen.append(True)
            return result

        self.e.run = run

        def runners(owner, repo):
            busy = bool(runtime_seen)
            return [{"name": "r1", "id": 5, "busy": busy}]

        self.e.gh.runners = runners
        self.e.reap(apply=True)
        self.assertTrue(runtime_seen)
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "busy")

    def test_reap_paths(self):
        rows = [("young", "m1", "starting", NOW - 10, None),
                ("offline", "m2", "stopping", NOW - 10, None),
                ("busy", "m1", "stopping", NOW - 10, None),
                ("unregistered", "m1", "stopping", NOW - 10, None)]
        add_machine(self.db, "m2", online=0)
        for name, m, st, at, rid in rows:
            self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at,runner_id) VALUES(?,?,'alice/app',?,?,?)",
                      (name, m, st, at, rid))
        self.g.runners_["alice/app"] = [{"name": "busy", "id": 5, "busy": True, "status": "online"}]
        self.e.reap(apply=True)
        states = {r["name"]: r["state"] for r in self.db.q("SELECT name,state FROM runners")}
        self.assertEqual(states, {"young": "starting", "offline": "stopping", "busy": "busy", "unregistered": "gone"})
        self.assertEqual(self.g.deleted, [])  # nothing registered, no runner id: no GitHub delete


class TickAndStats(unittest.TestCase):
    def test_tick_skips_when_dispatch_lock_held(self):
        e, db, g, sh = make_engine()
        with db.operation("dispatch"):
            e.tick()
        self.assertEqual(sh.cmds, [])
        self.assertIsNone(e.planned[2])

    def test_tick_live_reaps_and_skips_inventory_when_discovery_busy(self):
        e, db, g, sh = make_engine()
        add_machine(db, "m1")
        db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-m1-x','m1','alice/app','stopping',?)", (NOW,))
        with db.operation("discovery"):
            e.tick()
        self.assertFalse(any(c[-2:] == ["status", "--json"] for c in sh.cmds))
        self.assertEqual(db.one("SELECT state FROM runners")["state"], "gone")
        self.assertEqual(e.planned[2], NOW)

    def test_stats_ignore_rows_without_created_at(self):
        e, db, *_ = make_engine()
        db.x("""INSERT INTO jobs(id,repo,labels,runner_name,status,conclusion,created_at,started_at,completed_at)
                VALUES(1,'alice/app','[]','GitHub Actions 1','completed','success',NULL,?,?)""", (NOW - 20, NOW - 10))
        db.x("""INSERT INTO jobs(id,repo,labels,runner_name,status,conclusion,created_at,started_at,completed_at)
                VALUES(2,'alice/app','["self-hosted","fleet"]','cipool-box-1','completed','failure',?,?,?)""",
             (NOW - 30, NOW - 20, NOW - 10))
        self.assertEqual(e.stats(), [{"repo": "alice/app", "runner": "pool", "jobs": 1, "queue_p50": 10.0,
                                      "queue_p90": 10.0, "run_p50": 10.0, "run_p90": 10.0, "failed": 1}])
        self.assertIsNone(percentile([], 50))

    def test_stats_count_only_jobs_a_runner_ran(self):
        """Cancelled, skipped and never-assigned jobs measured waiting, not running (a stuck pool job read as 24 h)."""
        e, db, *_ = make_engine()
        rows = [(1, '["self-hosted","fleet"]', "cipool-box-1", "success", 300),
                (2, '["self-hosted","fleet"]', "", "cancelled", 86400),       # waited a day, never ran
                (3, '["self-hosted","fleet"]', "cipool-box-2", "cancelled", 0),  # cancelled by hand
                (4, '["ubuntu-latest"]', None, "skipped", 0),
                (5, '["linux"]', "cipool-box-3", "success", 600),              # a CIPool runner, whatever the labels
                (6, '["ubuntu-latest"]', "GitHub Actions 7", "success", 60)]
        for job, labels, runner, conclusion, run in rows:
            db.x("""INSERT INTO jobs(id,repo,labels,runner_name,status,conclusion,created_at,started_at,completed_at)
                    VALUES(?,'alice/app',?,?,'completed',?,?,?,?)""",
                 (job, labels, runner, conclusion, NOW - 90000, NOW - run - 10, NOW - 10))
        got = {r["runner"]: (r["jobs"], r["run_p50"]) for r in e.stats()}
        self.assertEqual(got, {"pool": (2, 450.0), "hosted": (1, 60.0)})


class Workers(unittest.TestCase):
    def test_add_ssh_worker_validation(self):
        e, db, *_ = make_engine()
        with self.assertRaisesRegex(ValueError, "SSH login"):
            e.add_ssh_worker("w", "w.example", "", 2, "always_on")
        with self.assertRaisesRegex(ValueError, "1–32"):
            e.add_ssh_worker("w", "w.example", "ci", 0, "always_on")
        with self.assertRaisesRegex(ValueError, "worker class"):
            e.add_ssh_worker("w", "w.example", "ci", 2, "spot")
        self.assertEqual(db.q("SELECT * FROM machines"), [])
        e.add_ssh_worker("w", "w.example", "ci", 2, "always_on")
        self.assertEqual(db.one("SELECT kind, enabled, slots FROM machines"), {"kind": "manual", "enabled": 0, "slots": 2})


class SnapshotHealthService(unittest.TestCase):
    def test_snapshot_marks_pool_and_prioritizable_jobs(self):
        e, db, g, _ = make_engine()
        add_repo(db, "alice/app")
        queue_job(g, "alice/app", 1)
        queue_job(g, "alice/app", 2, labels=("ubuntu-latest",))
        e.collect()
        jobs = {j["id"]: j for j in e.snapshot()["queue"]}
        self.assertEqual((jobs[1]["pool"], jobs[1]["can_prioritize"]), (True, True))
        self.assertEqual((jobs[2]["pool"], jobs[2]["can_prioritize"]), (False, False))

    def test_queue_follows_collection_scope_through_drain_without_losing_history(self):
        e, db, g, _ = make_engine()
        add_repo(db, "alice/app")
        queue_job(g, "alice/app", 1)
        queue_job(g, "alice/app", 2, labels=("ubuntu-latest",))
        e.collect()
        db.x("UPDATE jobs SET status='in_progress' WHERE id=1")
        db.x("UPDATE repos SET enabled=0")
        db.x("INSERT INTO runners(name,repo,state) VALUES('draining','alice/app','busy')")
        self.assertEqual({j["id"] for j in e.snapshot()["queue"]}, {1, 2})
        db.x("UPDATE runners SET state='gone'")
        state = e.snapshot()
        self.assertEqual(state["queue"], [])
        self.assertEqual({j["id"] for j in state["unmonitored_queue"]}, {1, 2})
        self.assertFalse(any(j["can_prioritize"] for j in state["unmonitored_queue"]))
        self.assertEqual(len(db.q("SELECT id FROM jobs")), 2)

    def test_snapshot_reports_repo_caps_for_the_dashboard(self):
        e, db, *_ = make_engine()
        add_repo(db, "alice/app")
        db.x("UPDATE repos SET max_slots=2, expected_job_minutes=12, concurrent_jobs=3 WHERE full_name='alice/app'")
        repo = next(r for r in e.snapshot()["repos"] if r["full_name"] == "alice/app")
        self.assertEqual((repo["max_slots"], repo["expected_job_minutes"], repo["concurrent_jobs"]), (2, 12, 3))

    def test_health_staleness_and_auth_with_app(self):
        e, *_ = make_engine()
        e.loop_health = {"discover": {"ok": True, "checked_at": NOW},
                         "tick": {"ok": True, "checked_at": NOW},
                         "router": {"ok": True, "checked_at": NOW - 10_000}}
        h = e.health()
        self.assertFalse(h["ok"])
        self.assertEqual({k: v["stale"] for k, v in h["loops"].items()}, {"discover": False, "tick": False, "router": True})
        e.loop_health["router"]["checked_at"] = NOW
        self.assertTrue(e.health()["ok"])
        app = mock.Mock(); app.status.return_value = {"configured": True}
        e.gh.tokens.app = app
        self.assertEqual(e.auth_status(), {"configured": True})
        app.status.assert_called_once_with(["alice", "bob"])

    def test_service_loop_records_health_and_alerts(self):
        e, db, *_ = make_engine(live=False)
        svc = Service(e)
        calls = []
        def ok():
            calls.append("ok")
        def bad():
            svc.stop_ev.set()
            raise RuntimeError("boom")
        svc.stop_ev.wait = lambda every: svc.stop_ev.set() if calls else None
        svc._loop("discover", ok, 0)
        self.assertEqual(e.loop_health["discover"], {"ok": True, "checked_at": NOW})
        svc.stop_ev.clear()
        svc._loop("tick", bad, 0)
        self.assertEqual(e.loop_health["tick"], {"ok": False, "checked_at": NOW})
        self.assertTrue(db.one("SELECT 1 FROM alerts WHERE kind='service-error' AND key='tick'"))

    def test_service_continues_after_failure_to_persist_an_alert(self):
        e, db, *_ = make_engine(live=False)
        svc = Service(e)
        cycle = mock.Mock(side_effect=RuntimeError("cycle"))

        def run():
            if cycle.call_count:
                svc.stop_ev.set()
                return
            cycle()

        # Unrelated HTTP errors from other tests can be garbage-collected during this block and write a ResourceWarning
        # into the captured stderr (seen in CI). Collect them first and ignore them here, so the lines below are the
        # only output the service produced.
        gc.collect()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with mock.patch.object(db, "raise_alert", side_effect=OSError("test")), mock.patch("sys.stderr") as stderr:
                svc._loop("tick", run, 0)
        cycle.assert_called_once_with()
        self.assertTrue(e.loop_health["tick"]["ok"])
        written = "".join(c.args[0] for c in stderr.write.call_args_list)
        self.assertIn("cipool: tick cycle failed\nTraceback", written)
        self.assertIn("RuntimeError: cycle", written)
        self.assertIn("cipool: could not record the tick cycle failure\nTraceback", written)
        self.assertIn("OSError: test", written)

    def test_loop_failure_logging_survives_a_broken_stderr(self):
        with mock.patch("sys.stderr") as stderr:
            stderr.write.side_effect = BrokenPipeError()
            try:
                raise RuntimeError("cycle")
            except RuntimeError:
                engine._log_failure("cipool: tick cycle failed")

    def test_service_start_runs_each_loop_then_stops(self):
        e, db, *_ = make_engine(live=False)
        e.cfg.update(discovery_interval_s=3600, loop_interval_s=3600, router_interval_s=3600)
        ran = {name: threading.Event() for name in ("discover", "tick", "router")}
        e.discover = lambda: ran["discover"].set()
        e.tick = lambda: (e.workers_checked.set(), ran["tick"].set())  # as Engine.tick does after its worker check
        e.router.run = lambda apply, can_apply: (self.assertFalse(apply), ran["router"].set())
        svc = Service(e)
        svc.start()
        for ev in ran.values():
            self.assertTrue(ev.wait(5))
        svc.stop()
        for t in svc.threads:
            t.join(5)
            self.assertFalse(t.is_alive())


    def test_router_sends_no_variable_write_after_stop(self):
        """stop() during a live router cycle: the write that has not gone out yet is refused, not sent."""
        e, db, g, _ = make_engine(live=True)
        add_repo(db, "alice/app")
        add_machine(db, "m1")
        g.usage["alice"] = {"usageItems": [{"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes",
                                            "quantity": 1900, "repositoryName": "app"}]}
        svc = Service(e)
        e.workers_checked.set()  # workers were checked since startup
        read = e.gh.get_variable

        def stop_during_read(login, repo):
            svc.stop()  # SIGTERM arrives while the router reads the live value
            return read(login, repo)
        with mock.patch.object(e.gh, "get_variable", side_effect=stop_during_read):
            svc._route()
        self.assertEqual([c for c in g.calls if c[0] in ("PATCH", "POST") and "variables" in c[1]], [])
        self.assertNotIn("alice/app", g.vars)
        running = Service(e)
        with mock.patch.object(e.gh, "get_variable", side_effect=read):
            running._route()  # a running service still writes
        self.assertIn("alice/app", g.vars)

    def test_router_holds_routing_until_the_first_tick_after_a_restart(self):
        """After a restart every worker's last check predates the process. Routing on that would treat a restart as
        a pool outage and switch repositories to hosted runners. Found on a deployed controller on 2026-12-21."""
        e, db, g, _ = make_engine(live=True)
        add_repo(db, "alice/app")
        add_machine(db, "m1")
        db.x("UPDATE machines SET probe_checked_at=?", (e.now() - 3600,))  # last checked by the previous process
        g.usage["alice"] = {"usageItems": [{"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes",
                                            "quantity": 1900, "repositoryName": "app"}]}
        svc = Service(e)
        with mock.patch.object(svc, "_await_workers_checked", return_value=False) as wait, \
                mock.patch.object(e.router, "run") as run:
            svc._route()
        self.assertLessEqual(wait.call_args.args[0], svc.hang_limit_s / 2, "the wait stays under the watchdog")
        run.assert_not_called()
        self.assertNotIn("alice/app", g.vars, "existing routing held")

        def check_worker():  # a successful probe, as reconcile_machines records it
            db.x("UPDATE machines SET online=1, probe_checked_at=?", (e.now(),))

        # The first tick checks the worker; a failure later in that tick must not keep routing held.
        with mock.patch.object(e, "reconcile_machines", side_effect=check_worker), \
                mock.patch.object(e, "health_pass", side_effect=RuntimeError("a later step keeps failing")):
            with self.assertRaises(RuntimeError):
                e.tick()
        self.assertTrue(e.workers_checked.is_set())
        fresh = Service(e)  # no one-cycle hold left to spend: routing proceeds because workers were checked
        with mock.patch.object(fresh, "_await_workers_checked", wraps=fresh._await_workers_checked) as wait:
            fresh._route()
        wait.assert_called_once()
        self.assertIn("alice/app", g.vars)
        self.assertNotIn("no pool machine online", " ".join(
            r["reason"] for r in db.q("SELECT reason FROM decisions WHERE repo='alice/app'")))

    def test_router_holds_at_most_one_cycle_when_workers_are_never_checked(self):
        e, db, g, _ = make_engine(live=True)
        add_repo(db, "alice/app")
        svc = Service(e)
        with mock.patch.object(svc, "_await_workers_checked", return_value=False), \
                mock.patch.object(e.router, "run") as run:
            svc._route()
            run.assert_not_called()
            svc._route()
            run.assert_called_once()

    def test_router_startup_wait_ends_when_the_service_stops(self):
        e, db, *_ = make_engine(live=False)
        svc = Service(e)
        threading.Timer(0.2, svc.stop_ev.set).start()
        started = time.monotonic()
        with mock.patch.object(e.router, "run") as run:
            svc._route()
        self.assertLess(time.monotonic() - started, 5)
        run.assert_not_called()


class ServiceDrain(unittest.TestCase):
    """R4 graceful stop. SIMULATED: real threads, fake GitHub and shell; no supervisor or signal is involved."""

    def _service(self, grace_s, blocker):
        e, db, *_ = make_engine(live=False)
        e.cfg.update(discovery_interval_s=3600, loop_interval_s=3600, router_interval_s=3600)
        e.tick = lambda: None
        e.router.run = lambda apply, can_apply: None
        e.discover = blocker
        svc = Service(e, stop_grace_s=grace_s)
        return e, svc

    def test_stop_waits_for_a_running_cycle_to_finish(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def discover():
            started.set()
            release.wait(5)
            finished.set()
        e, svc = self._service(5, discover)
        svc.start()
        self.assertTrue(started.wait(5))
        threading.Timer(0.2, release.set).start()
        self.assertEqual(svc.stop(), [])
        self.assertTrue(finished.is_set(), "stop() returned before the running cycle finished")
        self.assertTrue(e.draining.is_set())
        self.assertFalse(any(t.is_alive() for t in svc.threads))

    def test_stop_gives_up_after_the_grace_period_and_names_the_loop(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def discover():
            started.set()
            release.wait(5)
        e, svc = self._service(0.1, discover)
        svc.start()
        self.assertTrue(started.wait(5))
        self.assertEqual(svc.stop(), ["discover"])

    def test_stop_closes_admission_while_an_invitation_send_is_in_progress(self):
        e, svc = self._service(5, lambda: None)
        results = []
        worker = threading.Thread(target=lambda: results.append(svc.stop()))
        try:
            with e.invitation_send_gate() as admitted:
                self.assertTrue(admitted)
                worker.start()
                self.assertTrue(e.draining.wait(2), "drain stayed open during the send")
                self.assertTrue(svc.stop_ev.is_set())
                with e.invitation_apply() as gate:
                    self.assertIsNone(gate)
                with e.invitation_send_gate() as next_admitted:
                    self.assertFalse(next_admitted)
                self.assertTrue(worker.is_alive(), "stop returned while the send was still in progress")
        finally:
            if worker.ident is not None:
                worker.join(5)
        self.assertEqual(results, [[]])

    def _apply_in_flight(self, e, release):
        started, finished = threading.Event(), threading.Event()

        def apply():
            with e.invitation_apply() as gate:
                self.assertTrue(callable(gate))
                started.set()
                release.wait(5)
                finished.set()
        threading.Thread(target=apply, daemon=True).start()
        self.assertTrue(started.wait(5))
        return finished

    def test_stop_waits_for_a_running_invitation_apply(self):
        release, waiting, stopped = threading.Event(), threading.Event(), threading.Event()
        e, svc = self._service(5, lambda: None)
        svc.start()
        self.addCleanup(svc.stop)
        self.addCleanup(release.set)
        finished = self._apply_in_flight(e, release)
        real_wait = e.wait_invitation_applies
        results = []

        def wait_for_applies(deadline):
            waiting.set()
            return real_wait(deadline)

        def stop():
            results.append(svc.stop())
            stopped.set()

        stopper = threading.Thread(target=stop)
        with mock.patch.object(e, "wait_invitation_applies", side_effect=wait_for_applies):
            stopper.start()
            try:
                self.assertTrue(waiting.wait(2), "stop() did not wait for the invitation apply")
                self.assertFalse(stopped.wait(0.1), "stop() returned while the invitation apply was blocked")
            finally:
                release.set()
                stopper.join(5)
        self.assertFalse(stopper.is_alive(), "stop() did not finish after the invitation apply completed")
        self.assertEqual(results, [[]])
        self.assertTrue(finished.is_set(), "stop() returned before the invitation apply finished")
        self.assertEqual(e._active_invitation_applies, 0)
        with e.invitation_apply() as gate:
            self.assertIsNone(gate, "an apply started after drain began")

    def test_stop_names_an_invitation_apply_still_running_after_grace(self):
        release = threading.Event()
        self.addCleanup(release.set)
        e, svc = self._service(0.1, lambda: None)
        finished = self._apply_in_flight(e, release)
        started = time.monotonic()
        self.assertEqual(svc.stop(), ["collaborator invitations"])
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(finished.is_set())

    def test_stop_grace_includes_waiting_for_the_invitation_send_gate(self):
        e, svc = self._service(0.1, lambda: None)
        real_drain, real_wait = e.begin_drain, e.wait_invitation_applies
        deadlines = {}

        def begin_drain(deadline=None):
            deadlines["drain"] = deadline
            return real_drain(deadline=deadline)

        def wait_for_applies(deadline):
            deadlines["applies"] = deadline
            return real_wait(deadline)

        with e.invitation_apply() as send_gate, \
                mock.patch.object(e, "begin_drain", side_effect=begin_drain), \
                mock.patch.object(e, "wait_invitation_applies", side_effect=wait_for_applies):
            with send_gate() as admitted:
                self.assertTrue(admitted)
                results, durations, bounds, finished = [], [], [], threading.Event()

                def stop():
                    started = time.monotonic()
                    unfinished = svc.stop()
                    durations.append(time.monotonic() - started)
                    bounds.extend((started + svc.stop_grace_s, time.monotonic() + svc.stop_grace_s))
                    results.extend(unfinished)
                    finished.set()

                worker = threading.Thread(target=stop, daemon=True)
                worker.start()
                self.assertTrue(finished.wait(2), "stop failed to return while the send gate was held")
                worker.join(1)
                self.assertLess(durations[0], 0.3, "stop waited beyond its grace deadline for a live send")
                self.assertEqual(results, ["collaborator invitations"])
        # The drain and the wait for applies share the one stop deadline rather than each taking a full grace period.
        self.assertEqual(deadlines["drain"], deadlines["applies"])
        self.assertTrue(bounds[0] <= deadlines["drain"] <= bounds[1])

    def test_grace_comes_from_config_and_is_validated(self):
        e, *_ = make_engine(live=False)
        self.assertEqual(Service(e).stop_grace_s, 20)
        e.cfg["stop_grace_s"] = 45
        self.assertEqual(Service(e).stop_grace_s, 45)
        for bad in (-1, 601, 2.5, "20", True):
            with self.assertRaisesRegex(ValueError, "stop_grace_s"):
                engine.validate_stop_grace(bad)

    def _live_engine(self):
        e, db, g, sh = make_engine()
        add_repo(db, "alice/app")
        add_machine(db, "m1")
        queue_job(g, "alice/app", 1)
        e._sync_inventory = e.reconcile_machines = lambda: None  # probes are covered elsewhere; keep m1 online
        return e, db, g, sh

    def test_draining_tick_launches_and_reaps_nothing(self):
        e, db, g, sh = self._live_engine()
        db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('old','m1','alice/app','stopping',?)", (NOW,))
        e.draining.set()
        e.tick()
        self.assertEqual(e.last_plan[0]["action"], "spawn")  # planned, not launched
        self.assertEqual(docker_runs(sh), [])
        self.assertFalse(any("generate-jitconfig" in p for _, p in g.calls))
        self.assertEqual(db.one("SELECT state FROM runners WHERE name='old'")["state"], "stopping")

    def test_drain_during_a_launch_leaves_the_runner_for_the_next_start(self):
        """Stop arrives after GitHub minted the JIT config: no container starts; the row stays for the next reap."""
        e, db, g, sh = self._live_engine()
        mint = e.gh.jit_config

        def mint_then_stop(*args, **kwargs):
            result = mint(*args, **kwargs)
            e.draining.set()
            return result
        with mock.patch.object(e.gh, "jit_config", side_effect=mint_then_stop):
            e.tick()
        self.assertEqual(docker_runs(sh), [])
        self.assertEqual(db.one("SELECT state FROM runners")["state"], "stopping")
        first = db.one("SELECT name FROM runners")["name"]
        e.draining.clear()  # the next start
        e.now = lambda: NOW + 3600  # past the spawn grace, so reap cleans the leftover row
        e.tick()
        self.assertEqual(db.one("SELECT state FROM runners WHERE name=?", (first,))["state"], "gone")

    def test_draining_health_pass_does_not_reap(self):
        e, db, g, sh = make_engine()
        add_repo(db, "alice/app")
        add_machine(db, "m1")
        report = {"machines": {}, "stuck_runners": [{"name": "r1", "machine": "m1", "repo": "alice/app",
                                                    "reasons": ["x"], "reason": "x", "auto_unblock": "reap",
                                                    "auto_unblock_source": "worker"}]}
        e.draining.set()
        with mock.patch.object(e, "health_report", return_value=report), \
                mock.patch.object(e, "_unblock") as unblock:
            e.health_pass()
        unblock.assert_not_called()


class ServiceWatchdog(unittest.TestCase):
    """Simulated: fake clock and fake exit; the decision is checked without running the watchdog thread."""

    def setUp(self):
        self.e, self.db, *_ = make_engine(live=False)
        self.clock = [NOW]
        self.e.now = lambda: self.clock[0]
        self.exits = []
        self.svc = Service(self.e, hang_limit_s=900, exit=self.exits.append)
        self.svc.stop_ev.wait = lambda every: self.svc.stop_ev.set()  # one cycle per _loop call

    def test_long_hung_cycle_triggers_exit(self):
        seen = []
        def hangs():
            self.clock[0] += 901
            seen.append(self.svc.hung_loops(self.e.now()))
        self.svc._loop("router", hangs, 0)
        self.assertEqual(seen, [[("router", 901)]])
        self.svc.cycle_started["router"] = NOW  # the same cycle, still running
        self.svc.stop_ev.clear()
        ticks = iter([False, True])
        self.svc.stop_ev.wait = lambda every: next(ticks)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.svc._watch()
        self.assertEqual(self.exits, [3])
        self.assertIn("router cycle running 901s (limit 900s)", err.getvalue())

    def test_cycle_that_raised_does_not_trigger_exit(self):
        def fails():
            self.clock[0] += 5
            raise RuntimeError("boom")
        self.svc._loop("tick", fails, 0)
        self.clock[0] += 10_000
        self.assertEqual(self.svc.hung_loops(self.e.now()), [])
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='service-error' AND key='tick'"))

    def test_fast_cycle_does_not_trigger_exit(self):
        seen = []
        def quick():
            self.clock[0] += 899
            seen.append(self.svc.hung_loops(self.e.now()))
        self.svc._loop("discover", quick, 0)
        self.assertEqual(seen, [[]])

    def test_finished_cycle_clears_its_start_time(self):
        during = []
        self.svc._loop("discover", lambda: during.append(dict(self.svc.cycle_started)), 0)
        self.assertEqual(during, [{"discover": NOW}])
        self.assertEqual(self.svc.cycle_started, {})

    def test_watchdog_stays_quiet_until_stopped_when_nothing_hangs(self):
        self.svc.cycle_started["tick"] = NOW
        self.clock[0] += 900
        ticks = iter([False, False, True])
        self.svc.stop_ev.wait = lambda every: next(ticks)
        self.svc._watch()
        self.assertEqual(self.exits, [])


if __name__ == "__main__":
    unittest.main()
