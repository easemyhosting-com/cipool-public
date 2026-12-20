import signal
"""SIMULATED: subprocess, sockets and Docker/SSH are faked. Nothing touches real hosts."""
import contextlib, errno, json, os, select, shlex, shutil, subprocess, sys, tempfile, time, unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import machines
from cipool.db import DB

IMAGE = "registry.example/runner@sha256:" + "a" * 64
CFG = {"image": IMAGE, "uid": 1000, "gid": 1000, "entrypoint": "/usr/local/bin/cipool-runner"}


def res(code=0, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)



def _process_states(proc="/proc", timeout=10):
    """(pid, state letter) for every process. A zombie's state is Z.

    Each stat file is read as bytes: it includes the process name, which need not be valid UTF-8. Only the state field,
    after the last ")", is decoded. Without /proc, `ps` is bounded by `timeout` seconds, and a `ps` that fails raises
    instead of reporting no processes: only a successful scan can show that a session is empty."""
    if os.path.isdir(proc):
        found = []
        for p in os.listdir(proc):
            if not p.isdigit():
                continue
            try:
                with open(os.path.join(proc, p, "stat"), "rb") as f:
                    found.append((int(p), f.read().rsplit(b")", 1)[1].split()[0].decode("ascii")))
            except (OSError, IndexError, UnicodeDecodeError):
                pass
        return found
    scan = subprocess.run(["ps", "-A", "-o", "pid=,stat="], capture_output=True, text=True, timeout=max(0.1, timeout))
    if scan.returncode != 0:
        raise RuntimeError(f"process scan failed (ps exit {scan.returncode})")
    lines = scan.stdout.splitlines()
    return [(int(pid), stat[:1]) for pid, stat in (line.split(None, 1) for line in lines if line.strip())]


def _session_members(sid, timeout=10):
    """PIDs of every live process in session `sid`, including any that moved to their own process group (GNU `timeout`
    does, so a bounded runtime call is not in the launch's group). A zombie has exited: where nothing reaps orphans (a
    container whose PID 1 does not), an exited watchdog stays listed with its session ID, so it is not counted."""
    members = []
    for pid, state in _process_states(timeout=timeout):
        if state == "Z":
            continue
        try:
            if os.getsid(pid) == sid:
                members.append(pid)
        except OSError:
            pass
    return members


def _end_session(sid, timeout=10):
    """Kill every process in session `sid` until none is left. Returns False if one survived `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        members = _session_members(sid, timeout=deadline - time.monotonic())
        if not members:
            return True
        if time.monotonic() > deadline:
            return False
        for pid in members:
            _kill_session_member(pid, sid)
        time.sleep(0.05)


def _kill_session_member(pid, sid):
    """SIGKILL `pid` only if it is still in session `sid`: the PID came from an earlier scan, and the member may have
    exited and its PID been reused since. Where the OS has process handles (Linux pidfd), membership is checked after
    the handle is taken and the signal goes through it, so a reused PID is never signalled. Elsewhere (macOS, or a
    kernel or sandbox that refuses pidfd_open) membership is read again just before the signal, which narrows the
    window but cannot close it."""
    def recheck_and_kill():
        try:
            if os.getsid(pid) == sid:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None:
        recheck_and_kill()
        return
    try:
        fd = pidfd_open(pid)
    except OSError as error:
        if error.errno != errno.ESRCH:
            recheck_and_kill()  # no handle (ENOSYS, EPERM, ...): that does not mean the process has exited
        return
    try:
        # Read after the handle was taken: a PID reused before then is no longer in the session, and one reused after
        # it is not the process the handle names, which the signal below then misses (ESRCH).
        if os.getsid(pid) == sid:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    except OSError:
        pass
    finally:
        os.close(fd)


def _end_session_or_fail(test, sid):
    """Test cleanup: end session `sid`, and fail the test if a process in it survives (it may still use the fixture)."""
    if not _end_session(sid):
        test.fail(f"session {sid} still has a live process after cleanup")


def _wait_session_exit(test, sid, timeout=15):
    """Wait, bounded, until session `sid` (a launch and the watchdog it started) has no process left."""
    deadline = time.monotonic() + timeout
    # Each scan gets only the time left, so a stalled `ps` cannot hold the caller past its deadline.
    while _session_members(sid, timeout=max(0.1, deadline - time.monotonic())):
        if time.monotonic() > deadline:
            test.fail("the watchdog did not exit")
        time.sleep(0.1)


def _member_alive(pid, start):
    """True while `pid` is a live process (not a zombie) that started at `start` (machines.process_start)."""
    return dict(_process_states()).get(pid, "Z") != "Z" and machines.process_start(pid) == start


def _kill_member(pid, start):
    """Test cleanup: SIGKILL the process `pid` only if it is still the one that started at `start`. Where Linux pidfd
    exists, identity is checked after the handle is taken and the signal goes through it, so a reused PID is never
    signalled; elsewhere it is checked again just before the signal."""
    pidfd_open = getattr(os, "pidfd_open", None)
    fd = None
    if pidfd_open is not None:
        try:
            fd = pidfd_open(pid)
        except OSError as error:
            if error.errno == errno.ESRCH:
                return
    try:
        if not _member_alive(pid, start):
            return
        if fd is not None:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    finally:
        if fd is not None:
            os.close(fd)


def _end_tracked_client(name, process, timeout=10):
    """Test cleanup for a client started by attached_launch. A live client is ended by tracked termination, which signals
    its group only under the client's reap lock while it is unreaped. Once it has been reaped its group ID may belong to
    another process group, so no raw group signal is sent.

    If tracked termination did not finish, the client is killed and reaped (bounded) under its reap lock, and then, with
    the lock released, its monitor gets `timeout` seconds to release the pending mark. Cleanup fails (AssertionError, or
    TimeoutExpired from the reap) rather than clearing the tracking of a client that is not confirmed reaped."""
    if not machines.terminate_launch(name, wait_s=2):
        with machines._reap_lock(process):
            if process.returncode is None:
                process.kill()  # the client itself only, never its group
                process.wait(timeout=timeout)
        deadline = time.monotonic() + timeout
        while machines.launch_pending(name) and time.monotonic() < deadline:
            time.sleep(0.05)
        if machines.launch_pending(name):
            raise AssertionError(f"the launch monitor for {name} did not release its pending mark")
    machines._LAUNCH_CLIENTS.pop(name, None)
    machines._PENDING_LAUNCHES.pop(name, None)


@contextlib.contextmanager
def _keep_dir():
    """A temporary directory that the caller removes in cleanup, after the watchdogs it hosts have been stopped."""
    path = tempfile.mkdtemp()
    yield path


# The session leader of every test launch: it runs the launch as its child, reports the launch's exit status on a pipe,
# and exits. The fixture reaps it only after the last scan of its session, so its PID, which is the session ID, cannot
# be reused by another session while cleanup scans for members of this one.
_SESSION_ANCHOR = ("import os, subprocess, sys\n"
                   "code = subprocess.call(sys.argv[2:])\n"  # close_fds: the launch does not hold the status pipe
                   "os.write(int(sys.argv[1]), b'%d\\n' % code)\n")


def _reap_anchor(anchor, status):
    os.close(status)
    anchor.wait(timeout=10)


def _launch(test, args, **kwargs):
    """Run a launch in its own session and wait for it to exit. Every process in that session (any watchdog it started,
    and a bounded runtime call in its own process group) is killed in test cleanup, which runs before the test's
    directory is removed, so no watchdog outlives its test or keeps calling a fake runtime. The result's `sid` names
    the session; its leader is a fixture-owned anchor that stays unreaped until cleanup has scanned the session."""
    kwargs.setdefault("stdout", subprocess.DEVNULL)
    kwargs.setdefault("stderr", subprocess.DEVNULL)
    timeout = kwargs.pop("timeout", 20)
    kwargs.pop("text", None)
    data = kwargs.pop("input", None)
    status, status_w = os.pipe()
    try:
        anchor = subprocess.Popen([sys.executable, "-c", _SESSION_ANCHOR, str(status_w), *args], start_new_session=True,
                                  stdin=subprocess.PIPE if data is not None else None, pass_fds=(status_w,),
                                  env=kwargs.pop("env", None), **kwargs)
    except BaseException:
        os.close(status)
        raise
    finally:
        os.close(status_w)
    # Cleanups run last-in first-out: the session is ended first, and only then is its anchor reaped.
    test.addCleanup(_reap_anchor, anchor, status)
    test.addCleanup(_end_session_or_fail, test, anchor.pid)
    if data is not None:
        with anchor.stdin:
            anchor.stdin.write(data.encode())
    deadline = time.monotonic() + timeout
    line = b""
    while not line.endswith(b"\n"):
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([status], [], [], left)[0]:
            raise subprocess.TimeoutExpired(args, timeout)
        chunk = os.read(status, 64)
        if not chunk:
            raise AssertionError("the launch anchor exited without reporting the launch's status")
        line += chunk
    result = subprocess.CompletedProcess(args, int(line), None, None)
    result.sid = anchor.pid
    return result


class Recorder:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, cmd, input=None, timeout=60):
        self.calls.append((cmd, input, timeout))
        r = self.results.pop(0) if self.results else res()
        if isinstance(r, BaseException):
            raise r
        return r


class RunnerConfig(unittest.TestCase):
    def test_rejects_root_or_non_int_ids_and_unverified_entrypoint(self):
        for bad in ({"uid": 0}, {"gid": 0}, {"uid": "1000"}, {"gid": 2**31}):
            with self.assertRaisesRegex(ValueError, "non-root"):
                machines.validate_runner_config({**CFG, **bad})
        with self.assertRaisesRegex(ValueError, "stdin-capable"):
            machines.validate_runner_config({**CFG, "entrypoint": "/bin/sh"})
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            machines.validate_runner_config({**CFG, "image": "registry.example/runner:latest"})
        machines.validate_runner_config(CFG)


class Tailscale(unittest.TestCase):
    def test_status_failures_return_empty(self):
        self.assertEqual(machines.tailscale_status(Recorder(res(1))), (None, []))
        self.assertEqual(machines.tailscale_status(Recorder(res(0, "not json"))), (None, []))
        self.assertEqual(machines.tailscale_status(Recorder(res(0, "[1]"))), (None, []))
        self.assertEqual(machines.tailscale_status(Recorder(res(0, '{"Self": null}'))), (None, []))

    def test_status_prefers_ipv4_when_cluster_keeps_its_dns(self):
        peer = {"HostName": "worker", "DNSName": "worker.example.ts.net.", "ID": "test-peer",
                "TailscaleIPs": ["2001:db8::1", "192.0.2.42"]}
        payload = json.dumps({"Self": peer, "Peer": {"test": peer}})
        _, peers = machines.tailscale_status(Recorder(res(0, payload)), env={"CIPOOL_TAILSCALE_PREFER_IP": "1"})
        self.assertEqual(peers[0]["host"], "192.0.2.42")
        self.assertEqual(peers[0]["node_id"], "test-peer")

    def test_cli_path_and_socket(self):
        on_path = dict(which=lambda _: "/usr/bin/tailscale", isfile=lambda _: True)
        app_only = dict(which=lambda _: None, isfile=lambda p: p == machines.MACOS_TAILSCALE)
        self.assertEqual(machines.tailscale_cmd("ip", env={}, exists=lambda _: False, **on_path),
                         ["/usr/bin/tailscale", "ip"])
        self.assertEqual(machines.tailscale_cmd("ip", env={}, exists=lambda _: False, **app_only),
                         [machines.MACOS_TAILSCALE, "ip"])
        self.assertEqual(machines.tailscale_cmd("ip", env={}, which=lambda _: None, isfile=lambda _: False,
                                               exists=lambda _: False),
                         ["tailscale", "ip"])
        env = {"CIPOOL_TAILSCALE": "/opt/ts", "CIPOOL_TAILSCALE_SOCKET": "/run/ts.sock"}
        self.assertEqual(machines.tailscale_cmd("status", "--json", env=env, **app_only),
                         ["/opt/ts", "--socket", "/run/ts.sock", "status", "--json"])

    def test_configured_detection(self):
        nothing = lambda _: False
        self.assertFalse(machines.tailscale_configured({}, exists=nothing), "a bundled CLI alone is not a tailnet")
        self.assertTrue(machines.tailscale_configured({"CIPOOL_TAILSCALE_SOCKET": "/run/ts.sock"}, exists=nothing))
        self.assertTrue(machines.tailscale_configured({"CIPOOL_TAILSCALE": "/opt/ts"}, exists=nothing))
        self.assertTrue(machines.tailscale_configured({}, exists=lambda p: p == "/var/run/tailscale/tailscaled.sock"))
        self.assertTrue(machines.tailscale_configured({}, exists=lambda p: p == machines.MACOS_TAILSCALE))

    def test_self_worker_flag(self):
        self.assertTrue(machines.tailscale_self_worker({}))
        self.assertTrue(machines.tailscale_self_worker({"CIPOOL_TAILSCALE_SELF_WORKER": "1"}))
        self.assertFalse(machines.tailscale_self_worker({"CIPOOL_TAILSCALE_SELF_WORKER": "0"}))

    def test_ip(self):
        rec = Recorder(res(0, "192.0.2.1\n192.0.2.2\n"))
        with mock.patch.dict(os.environ, {"CIPOOL_TAILSCALE": "tailscale"}), \
                mock.patch.object(machines, "_tailscale_socket", return_value=None):
            self.assertEqual(machines.tailscale_ip(rec), "192.0.2.1")
        self.assertEqual(rec.calls[0][0], ["tailscale", "ip", "-4"])
        self.assertIsNone(machines.tailscale_ip(Recorder(res(1, "192.0.2.1"))))
        self.assertIsNone(machines.tailscale_ip(Recorder(res(0, ""))))
        self.assertIsNone(machines.tailscale_ip(Recorder(OSError("no binary"))))


class SyncSSH(unittest.TestCase):
    def test_destination_reused_under_other_name_is_rejected_without_writes(self):
        db = DB(":memory:")
        self.addCleanup(db._mem.close)
        machines.sync_ssh_hosts(db, {"w1": "w1.example.test"})
        with self.assertRaisesRegex(ValueError, "another machine name"):
            machines.sync_ssh_hosts(db, {"w1": "w1.example.test", "w2": "W1.example.test"})
        self.assertEqual([r["name"] for r in db.q("SELECT name FROM machines")], ["w1"])


class ExecutorPaths(unittest.TestCase):
    def ssh(self, run, **m):
        return machines.SSHExecutor({"name": "w", "kind": "ssh", "host": "w.example.test", **m}, CFG, run)

    def test_base_command_is_abstract(self):
        with self.assertRaises(NotImplementedError):
            machines.Executor({"kind": "local"}, CFG)._command("true")

    def test_check_connection_local_skips_socket(self):
        with mock.patch.object(machines.socket, "create_connection") as conn:
            ex = machines.LocalExecutor({"kind": "local"}, CFG, Recorder(res(0)))
            self.assertEqual(ex.check_connection(), "ready")
            conn.assert_not_called()
            self.assertEqual(machines.LocalExecutor({"kind": "local"}, CFG, Recorder(res(1))).check_connection(),
                             "docker_access")
            self.assertEqual(machines.LocalExecutor({"kind": "local"}, CFG, Recorder(OSError())).check_connection(),
                             "docker_access")
            self.assertEqual(machines.LocalExecutor({"kind": "local"}, CFG, Recorder(TimeoutError())).check_connection(),
                             "timed_out")

    def test_check_connection_remote_paths(self):
        rec = Recorder()
        self.assertEqual(self.ssh(rec, host="bad host;rm").check_connection(), "unreachable")
        self.assertEqual(self.ssh(rec, host=None).check_connection(), "unreachable")
        self.assertEqual(rec.calls, [])
        with mock.patch.object(machines.socket, "create_connection") as conn:
            self.assertEqual(self.ssh(Recorder(res(255))).check_connection(), "worker_access")
            conn.assert_not_called()
            self.assertEqual(self.ssh(Recorder(res(255, err="No route to host"))).check_connection(),
                             "unreachable")
            self.assertEqual(self.ssh(Recorder(OSError())).check_connection(), "worker_access")
            self.assertEqual(self.ssh(Recorder(res(1))).check_connection(), "docker_access")
            self.assertEqual(self.ssh(Recorder(res(0))).check_connection(), "ready")
            # invalid ssh user -> _command raises ValueError -> worker_access, nothing executed
            rec = Recorder()
            self.assertEqual(self.ssh(rec, ssh_user="-oProxy=x").check_connection(), "worker_access")
            self.assertEqual(rec.calls, [])

    def test_ssh_command_shape_and_user(self):
        cmd = self.ssh(Recorder(), ssh_user="ci")._command("echo hi")
        self.assertEqual(cmd[-3:], ["--", "ci@w.example.test", "echo hi"])
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertEqual(self.ssh(Recorder())._command("x")[-2], "w.example.test")

    def test_list_failure_raises(self):
        with self.assertRaisesRegex(RuntimeError, "list failed"):
            self.ssh(Recorder(res(1))).list()

    def test_start_rejects_bad_name_and_jit_before_running(self):
        rec = Recorder()
        ex = machines.LocalExecutor({"kind": "local"}, CFG, rec)
        with self.assertRaisesRegex(ValueError, "bad runner name"):
            ex.start("-bad", "o/r", "JIT")
        for jit in ("", "a b", None, "x\ny"):
            with self.assertRaisesRegex(ValueError, "bootstrap"):
                ex.start("r1", "o/r", jit)
        self.assertEqual(rec.calls, [])

    def test_start_failure_raises_and_jit_only_on_stdin(self):
        rec = Recorder(res(1))
        ex = machines.LocalExecutor({"kind": "local"}, {**CFG, "memory": "2g", "cpus": 2}, rec)
        with self.assertRaisesRegex(RuntimeError, "launch failed"):
            ex.start("r1", "o/r", "SECRETJIT")
        cmd, stdin, timeout = rec.calls[0]
        self.assertEqual(stdin, "SECRETJIT\n")
        self.assertNotIn("SECRETJIT", " ".join(cmd))
        self.assertIn("--memory 2g", cmd[2])
        self.assertIn("--cpus 2", cmd[2])

    def test_start_wraps_run_in_worker_lifetime_watchdog(self):
        rec = Recorder()
        ex = machines.LocalExecutor({"kind": "local"}, {**CFG, "max_job_seconds": 3600, "worker_lifetime_watchdog": True}, rec)
        ex.start("r1", "o/r", "SECRETJIT")
        cmd = rec.calls[0][0][2]
        # The watchdog body is passed to `sh -c` as one quoted argument, under perl's setpgrp where perl works.
        self.assertTrue(cmd.startswith(machines.NEED_BOUND + "; " + machines.NEED_CLOCK + "; m=$$; " + machines.BOUND + "; { { if perl -e 1 >/dev/null 2>&1; then exec perl "
                                                             "-e 'setpgrp(0, 0) or exit 1; exec @ARGV' sh -c 'm=$1; trap '"))
        self.assertIn("e=$(( $(date +%s) + 4500 )); q=0; dl=0; r=1; echo armed; exec >/dev/null; while :; do", cmd)
        self.assertIn("sleep 5; done' cipool-watchdog \"$m\"; fi; } </dev/null", cmd)
        self.assertIn("docker run -i --rm --name r1 ", cmd)
        # The launch shell never cancels the watchdog: only the watchdog's own absence window stands it down.
        self.assertNotIn("kill $w", cmd)
        # A runtime exit of 86 is mapped to 1, so only the preflight can end a watchdog launch with NO_BOUND_EXIT.
        self.assertTrue(cmd.endswith(f"; s=$?; [ $s -eq {machines.NO_BOUND_EXIT} ] && s=1; exit $s"))
        # late + two polls: the first empty read counts one poll, so late + one poll elapses before stand-down.
        self.assertIn(f"[ $q -ge {machines.DEFAULT_LATE_CREATE_SECONDS + 2 * machines.LATE_CREATE_POLL_SECONDS} ]", cmd)
        self.assertIn(shlex.quote(machines.BOUND)[1:-1], cmd)
        self.assertLess(cmd.index("ps -aq"), cmd.index("docker run"))  # the run is the last foreground command
        self.assertNotIn("SECRETJIT", cmd)
        self.assertEqual(rec.calls[0][1], "SECRETJIT\n")

    def test_worker_lifetime_defaults_grace_and_podman(self):
        rec = Recorder()
        ex = machines.LocalExecutor({"kind": "local", "container_runtime": "podman"},
                                    {**CFG, "worker_lifetime_watchdog": True, "worker_lifetime_grace_seconds": 60}, rec)
        ex.start("r1", "o/r", "JIT")
        self.assertIn(f"e=$(( $(date +%s) + {machines.MAX_JOB_SECONDS + 60} )); q=0; dl=0; r=1; echo armed; exec >/dev/null; while :; do", rec.calls[0][0][2])
        self.assertEqual(machines.worker_lifetime_seconds({**CFG, "worker_lifetime_watchdog": True}),
                         machines.MAX_JOB_SECONDS + 900)
        self.assertIsNone(machines.worker_lifetime_seconds(CFG))

    def test_worker_lifetime_watchdog_disabled_leaves_plain_run(self):
        rec = Recorder()
        ex = machines.LocalExecutor({"kind": "local"}, {**CFG, "worker_lifetime_watchdog": False}, rec)
        ex.start("r1", "o/r", "JIT")
        cmd = rec.calls[0][0][2]
        self.assertTrue(cmd.startswith("docker run -i --rm --name r1 "))
        self.assertNotIn("sleep", cmd)
        self.assertNotIn("rm -f", cmd)
        self.assertIsNone(machines.worker_lifetime_seconds({"worker_lifetime_watchdog": False}))

    def test_worker_lifetime_config_validation(self):
        for bad in ({"worker_lifetime_watchdog": "no"}, {"worker_lifetime_grace_seconds": -1},
                    {"worker_lifetime_grace_seconds": "900"}, {"worker_lifetime_grace_seconds": True},
                    {"worker_lifetime_grace_seconds": machines.MAX_WORKER_LIFETIME_GRACE_SECONDS + 1}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "worker_lifetime"):
                machines.validate_runner_config({**CFG, **bad})
        machines.validate_runner_config({**CFG, "worker_lifetime_watchdog": False, "worker_lifetime_grace_seconds": 0})

    def test_ssh_launch_carries_watchdog_to_worker(self):
        rec = Recorder()
        machines.SSHExecutor({"name": "w", "kind": "ssh", "host": "w.example.test"},
                             {**CFG, "worker_lifetime_watchdog": True}, rec).start("r1", "o/r", "JIT")
        remote = rec.calls[0][0][-1]
        self.assertTrue(remote.startswith(machines.NEED_BOUND))
        self.assertIn("q=0; dl=0; r=1; echo armed; exec >/dev/null; while :; do", remote)

    def test_stop_paths(self):
        rec = Recorder()
        machines.LocalExecutor({"kind": "local"}, CFG, rec).stop("bad name;")
        self.assertEqual(rec.calls, [])
        rec = Recorder(res(1), res(0, "r1\n"))
        with self.assertRaisesRegex(RuntimeError, "could not remove"):
            machines.LocalExecutor({"kind": "local"}, CFG, rec).stop("r1")
        # rm failed but container already gone: tolerated
        machines.LocalExecutor({"kind": "local"}, CFG, Recorder(res(1), res(0, "other\n"))).stop("r1")

    def test_ssh_executor_invalid_destination(self):
        with self.assertRaisesRegex(ValueError, "invalid SSH destination"):
            self.ssh(Recorder(), host=123)._command("x")


class RealLaunch(unittest.TestCase):
    """Exercises the Popen path used with the default runner (subprocess faked)."""

    def proc(self, wait):
        p = mock.MagicMock()
        p.stdin = mock.MagicMock()
        p.wait.side_effect = wait
        return p

    def launch(self, p):
        ex = machines.LocalExecutor({"kind": "local"}, CFG)
        with mock.patch.object(machines.subprocess, "Popen", return_value=p) as popen, \
             mock.patch.object(machines.threading, "Thread") as thread:
            try:
                ex._launch("docker run x", "JIT\n")
            finally:
                self.popen_args = popen.call_args
                self.thread = thread
        return p

    def test_exit_zero_returns(self):
        p = self.launch(self.proc([0]))
        # The gate line goes on its own, then the payload.
        self.assertEqual(p.stdin.write.call_args_list, [mock.call(machines.GATE_OPEN), mock.call(b"JIT\n")])
        self.assertEqual(self.popen_args.args[0], [*machines.LAUNCH_GATE, "sh", "-c", "docker run x"])
        self.assertEqual(self.popen_args.kwargs["stdout"], subprocess.DEVNULL)
        self.thread.assert_not_called()

    def test_exit_nonzero_raises(self):
        with self.assertRaisesRegex(RuntimeError, "launch failed"):
            self.launch(self.proc([3]))

    def test_still_running_is_reaped_in_background(self):
        p = self.launch(self.proc(subprocess.TimeoutExpired("x", 0.2)))
        p.terminate.assert_not_called()
        self.thread.assert_called_once_with(target=mock.ANY, daemon=True)

    def test_delayed_failure_is_reported_by_monitor(self):
        p = self.proc([subprocess.TimeoutExpired("docker", 0.2), 127])
        failed = []
        with mock.patch.object(machines.subprocess, "Popen", return_value=p), \
                mock.patch.object(machines.threading, "Thread") as thread:
            thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
            machines.LocalExecutor({"kind": "local"}, CFG)._launch(
                "docker run x", "JIT\n", on_failure=failed.append)
        self.assertEqual(failed, [127])

    def test_write_error_terminates(self):
        p = self.proc([0])
        p.stdin.write.side_effect = BrokenPipeError
        with self.assertRaises(BrokenPipeError):
            self.launch(p)
        p.terminate.assert_called_once()
        self.thread.assert_called_once()
        self.assertTrue(self.thread.call_args.kwargs["daemon"])
        # The waiter holds the pending mark until the client has exited.
        self.thread.call_args.kwargs["target"]()
        p.wait.assert_called_once()


class Labels(unittest.TestCase):
    def test_no_arch(self):
        self.assertEqual(machines.machine_labels({"name": "Box", "extra_labels": " gpu, ,big "}),
                         ["self-hosted", "fleet", "linux", "m-box", "gpu", "big"])

    def test_extra_labels_are_normalized(self):
        self.assertEqual(machines.parse_extra_labels(" GPU, ,big,gpu,cuda-12.4,x_y "), ("gpu", "big", "cuda-12.4", "x_y"))
        self.assertEqual(machines.parse_extra_labels(""), ())

    def test_extra_labels_reject_unsafe_or_reserved_values(self):
        for text in ("a b", "gpu;rm -rf", "ünicode", "-lead", ".dot", "x" * 51, "a" * 601,
                     ",".join(f"l{i}" for i in range(11)),
                     "self-hosted", "fleet", "FLEET", "x64", "arm64", "linux", "macos",
                     "m-other-worker", "ubuntu-latest", "ubuntu-24.04", "windows-latest", "macos-15", "xcode-27"):
            with self.subTest(text=text[:20]), self.assertRaises(ValueError):
                machines.parse_extra_labels(text)

    def test_stored_invalid_labels_are_dropped_one_by_one(self):
        self.assertEqual(machines.machine_labels({"name": "Box", "arch": "x64",
                                                  "extra_labels": "linux,gpu,ubuntu-latest,a b,GPU"}),
                         ["self-hosted", "fleet", "x64", "linux", "m-box", "gpu"])



class PendingMarks(unittest.TestCase):
    """SIMULATED: a fake client process and fake threads. The pending mark must outlive the client."""

    def proc(self, wait):
        p = mock.MagicMock()
        p.stdin = mock.MagicMock()
        p.wait.side_effect = wait
        return p

    def tearDown(self):
        machines._PENDING_LAUNCHES.clear()

    def test_failed_stdin_write_keeps_mark_until_the_waiter_sees_the_client_exit(self):
        seen = []
        p = self.proc(lambda *a, **k: seen.append(machines.launch_pending("r-write")) or 0)
        p.stdin.write.side_effect = BrokenPipeError
        with mock.patch.object(machines.subprocess, "Popen", return_value=p), \
                mock.patch.object(machines.threading, "Thread") as thread:
            with self.assertRaises(BrokenPipeError):
                machines.attached_launch(machines._run, ["docker", "run"], "JIT\n", name="r-write")
        p.terminate.assert_called_once()
        self.assertTrue(machines.launch_pending("r-write"))  # terminate() alone does not end the client
        thread.call_args.kwargs["target"]()  # the waiter returns from wait()
        self.assertEqual(seen, [True])  # still marked while wait() was running
        self.assertFalse(machines.launch_pending("r-write"))

    def test_monitor_start_failure_releases_once_after_the_client_exits(self):
        machines._mark_pending("r-mon", 1)  # another launch of the same name: a double release would show here
        p = self.proc([subprocess.TimeoutExpired("docker", 0.2), 0, 0])
        started = []

        def thread(target, daemon):
            started.append(target)
            t = mock.MagicMock()
            t.start.side_effect = RuntimeError("cannot start thread") if len(started) == 1 else None
            return t

        with mock.patch.object(machines.subprocess, "Popen", return_value=p), \
                mock.patch.object(machines.threading, "Thread", side_effect=thread):
            with self.assertRaisesRegex(RuntimeError, "cannot start"):
                machines.attached_launch(machines._run, ["docker", "run"], "JIT\n", name="r-mon")
        p.terminate.assert_called_once()
        self.assertEqual(len(started), 2)
        self.assertEqual(machines._PENDING_LAUNCHES["r-mon"], 2)  # held until the waiter has seen the exit
        started[1]()
        self.assertEqual(machines._PENDING_LAUNCHES["r-mon"], 1)  # released exactly once
        started[1]()
        self.assertEqual(machines._PENDING_LAUNCHES["r-mon"], 1)

    def test_no_thread_at_all_waits_for_the_client_before_releasing(self):
        machines._mark_pending("r-nt", 1)
        order = []
        p = self.proc(None)
        calls = []

        def wait(timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("docker", 0.2)
            order.append(("wait", machines._PENDING_LAUNCHES["r-nt"]))
            return 0

        p.wait.side_effect = wait
        with mock.patch.object(machines.subprocess, "Popen", return_value=p), \
                mock.patch.object(machines.threading, "Thread", side_effect=RuntimeError("no threads")):
            with self.assertRaisesRegex(RuntimeError, "no threads"):
                machines.attached_launch(machines._run, ["docker", "run"], "JIT\n", name="r-nt")
        self.assertEqual(order, [("wait", 2)])  # still marked while it waited
        self.assertEqual(machines._PENDING_LAUNCHES["r-nt"], 1)  # then released once

    def test_start_failure_of_popen_releases_immediately(self):
        with mock.patch.object(machines.subprocess, "Popen", side_effect=OSError("no sh")):
            with self.assertRaises(OSError):
                machines.attached_launch(machines._run, ["docker", "run"], "JIT\n", name="r-popen")
        self.assertFalse(machines.launch_pending("r-popen"))


class WatchdogLateCreation(unittest.TestCase):
    """SIMULATED: a fake `docker` script on PATH; nothing talks to a real engine. Real POSIX sh runs the wrapper."""

    FAKE_DOCKER = """#!/bin/sh
d="$FAKE_DOCKER_DIR"
case "$1" in
  run) sleep 4; echo created >> "$d/log"; : > "$d/created" ;;
  rm) if [ -e "$d/created" ]; then rm -f "$d/created"; echo removed-after-create >> "$d/log";
      else echo rm-before-create >> "$d/log"; fi ;;
  ps) [ -e "$d/created" ] && echo abc123 ;;
esac
exit 0
"""

    def test_container_created_after_the_deadline_is_still_removed(self):
        import tempfile, time
        with _keep_dir() as tmp:
            self.addCleanup(shutil.rmtree, tmp, True)
            script = os.path.join(tmp, "docker")
            with open(script, "w") as f:
                f.write(self.FAKE_DOCKER)
            os.chmod(script, 0o755)
            # The deadline is checked every poll_s seconds, so it fires within a second here.
            cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 1, poll_s=1)
            env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
            _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log = os.path.join(tmp, "log")
            def read():
                if not os.path.exists(log):
                    return []
                with open(log) as f:
                    return f.read().split()

            deadline = time.time() + 10
            while time.time() < deadline and "removed-after-create" not in read():
                time.sleep(0.1)
            lines = read()
            self.assertIn("rm-before-create", lines)  # the timer fired while the pull was still running
            self.assertIn("created", lines)
            # and the late container did not escape it
            self.assertLess(lines.index("created"), lines.index("removed-after-create"))
            self.assertFalse(os.path.exists(os.path.join(tmp, "created")))


    FLAKY_DOCKER = """#!/bin/sh
d="$FAKE_DOCKER_DIR"
case "$1" in
  run) sleep 2; : > "$d/created" ;;
  rm) echo rm >> "$d/calls"
      n=$(wc -l < "$d/calls")
      if [ "$n" -le 2 ]; then exit 1; fi
      rm -f "$d/created"; echo removed >> "$d/log" ;;
  ps) n=$(wc -l < "$d/calls")
      if [ "$n" -le 2 ]; then exit 1; fi
      [ -e "$d/created" ] && echo abc123 ;;
esac
exit 0
"""

    def test_watchdog_retries_until_the_runtime_confirms_removal(self):
        """SIMULATED runtime that is unavailable for the first two removals, then recovers."""
        import tempfile, time
        with _keep_dir() as tmp:
            self.addCleanup(shutil.rmtree, tmp, True)
            script = os.path.join(tmp, "docker")
            with open(script, "w") as f:
                f.write(self.FLAKY_DOCKER)
            os.chmod(script, 0o755)
            open(os.path.join(tmp, "calls"), "w").close()
            # The launch shell exits at once (run_cmd is `true` after the container exists), so the retries must
            # come from the watchdog itself, not from the launch loop.
            cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 1, poll_s=1)
            env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
            _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.time() + 20
            while time.time() < deadline and not os.path.exists(os.path.join(tmp, "log")):
                time.sleep(0.1)
            with open(os.path.join(tmp, "calls")) as f:
                attempts = len(f.read().split())
            self.assertGreaterEqual(attempts, 3)  # two failures, then the confirmed removal
            self.assertTrue(os.path.exists(os.path.join(tmp, "log")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "created")))

    LATE_DOCKER = """#!/bin/sh
d="$FAKE_DOCKER_DIR"
echo "$1" >> "$d/calls"
case "$1" in
  run) ( sleep 2; echo created >> "$d/log"; : > "$d/created" ) </dev/null >/dev/null 2>&1 &
       exit 1 ;;
  rm) if [ -e "$d/created" ]; then rm -f "$d/created"; echo removed-after-create >> "$d/log"; fi ;;
  ps) [ -e "$d/created" ] && echo abc123 ;;
esac
exit 0
"""

    def run_wrapper(self, tmp, script, seconds, late_create_s, run_cmd="docker run -i --name r1 img"):
        path = os.path.join(tmp, "docker")
        with open(path, "w") as f:
            f.write(script)
        os.chmod(path, 0o755)
        cmd = machines.with_lifetime_watchdog("docker", "r1", run_cmd, seconds, late_create_s=late_create_s, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        return _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def lines(path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().split()

    def test_container_created_after_a_failed_launch_and_empty_ps_still_gets_its_deadline(self):
        """The launch returns nonzero with no container; ps is empty; the runtime then creates it late."""
        import tempfile, time
        with _keep_dir() as tmp:
            self.addCleanup(shutil.rmtree, tmp, True)
            result = self.run_wrapper(tmp, self.LATE_DOCKER, seconds=5, late_create_s=8)
            self.assertEqual(result.returncode, 1)  # the launch exit status is passed through
            log = os.path.join(tmp, "log")
            deadline = time.time() + 15
            while time.time() < deadline and "removed-after-create" not in self.lines(log):
                time.sleep(0.1)
            self.assertEqual(self.lines(log), ["created", "removed-after-create"])
            self.assertFalse(os.path.exists(os.path.join(tmp, "created")))

    def test_watchdog_stands_down_after_the_absence_window_without_removing_anything(self):
        import tempfile, time
        # The container never appears, and nothing else runs in the launch's session once the launch shell ends.
        quiet = self.LATE_DOCKER.replace(
            "run) ( sleep 2; echo created >> \"$d/log\"; : > \"$d/created\" ) </dev/null >/dev/null 2>&1 &\n", "run) ")
        self.assertNotIn("sleep 2", quiet)
        with _keep_dir() as tmp:
            self.addCleanup(shutil.rmtree, tmp, True)
            result = self.run_wrapper(tmp, quiet, seconds=30, late_create_s=2)
            # The watchdog itself exits (its session empties) well before its 30 s deadline.
            _wait_session_exit(self, result.sid, timeout=15)
            settled = self.lines(os.path.join(tmp, "calls"))
            self.assertNotIn("rm", settled)
            self.assertIn("ps", settled)

    def test_watchdog_launch_refuses_without_timeout_or_perl(self):
        """Both branches of the generated guard: no bounding tool refuses before anything starts; one tool proceeds."""
        import tempfile
        with _keep_dir() as tmp:
            self.addCleanup(shutil.rmtree, tmp, True)
            empty = os.path.join(tmp, "empty")
            with_timeout = os.path.join(tmp, "with-timeout")
            os.mkdir(empty)
            os.mkdir(with_timeout)
            marker = os.path.join(tmp, "docker-called")
            for d in (empty, with_timeout):
                with open(os.path.join(d, "docker"), "w") as f:
                    f.write(f"#!/bin/sh\n: > {shlex.quote(marker)}\n")
                os.chmod(os.path.join(d, "docker"), 0o755)
            with open(os.path.join(with_timeout, "timeout"), "w") as f:
                f.write("#!/bin/sh\nshift 3; exec \"$@\"\n")
            os.chmod(os.path.join(with_timeout, "timeout"), 0o755)
            os.symlink(shutil.which("true"), os.path.join(with_timeout, "true"))  # the guard's probe runs `true`
            cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60)
            refused = subprocess.run(["/bin/sh", "-c", cmd], input="JIT\n", text=True, env={"PATH": empty},
                                     capture_output=True, timeout=10)
            self.assertEqual(refused.returncode, machines.NO_BOUND_EXIT)
            self.assertIn("neither a timeout that accepts -k nor perl", refused.stderr)
            self.assertFalse(os.path.exists(marker), "nothing is started without a bounding tool")
            allowed = subprocess.run(["/bin/sh", "-c", machines.NEED_BOUND + "; echo started"], text=True,
                                     env={"PATH": with_timeout}, capture_output=True, timeout=10)
            self.assertEqual((allowed.returncode, allowed.stdout.strip()), (0, "started"))
            # b() itself never falls back to an unbounded call.
            unbounded = subprocess.run(["/bin/sh", "-c", machines.BOUND + "; b docker ps"],
                                       env={"PATH": empty}, capture_output=True, timeout=10)
            self.assertEqual(unbounded.returncode, 124)
            self.assertFalse(os.path.exists(marker))

    def test_bound_uses_only_flags_busybox_timeout_accepts_and_probes_them_first(self):
        """SIMULATED: fake `timeout` scripts. A real BusyBox binary is not run here."""
        for source in (machines.BOUND, machines.NEED_BOUND):
            self.assertNotIn("--", source.split("perl")[0], "no GNU-only long option such as --foreground")
            self.assertIn("timeout -k 5 30 ", source)
        with _keep_dir() as tmp:
            self.addCleanup(shutil.rmtree, tmp, True)
            old = os.path.join(tmp, "old-busybox")
            os.mkdir(old)
            marker = os.path.join(tmp, "docker-called")
            # Models a BusyBox timeout that predates -k: it prints usage and exits 1 for `-k`.
            with open(os.path.join(old, "timeout"), "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = -k ] && { echo usage >&2; exit 1; }\nexec \"$@\"\n")
            with open(os.path.join(old, "docker"), "w") as f:
                f.write(f"#!/bin/sh\n: > {shlex.quote(marker)}\n")
            for tool in ("timeout", "docker"):
                os.chmod(os.path.join(old, tool), 0o755)
            os.symlink(shutil.which("true"), os.path.join(old, "true"))
            refused = subprocess.run(["/bin/sh", "-c", machines.NEED_BOUND + "; echo started"], text=True,
                                     env={"PATH": old}, capture_output=True, timeout=10)
            self.assertEqual(refused.returncode, machines.NO_BOUND_EXIT, "a timeout that rejects -k does not count")
            # With perl present as well, b() skips the rejecting timeout and bounds the call with perl instead.
            perl = shutil.which("perl")
            if perl is None:
                self.skipTest("perl is required to exercise the fallback")
            os.symlink(perl, os.path.join(old, "perl"))
            bounded = subprocess.run(["/bin/sh", "-c", machines.NEED_BOUND + "; " + machines.BOUND + "; b docker ps"],
                                     env={"PATH": old}, capture_output=True, timeout=10)
            self.assertEqual(bounded.returncode, 0)
            self.assertTrue(os.path.exists(marker))

    def test_refused_launch_raises_a_clear_error(self):
        rec = Recorder(res(machines.NO_BOUND_EXIT))
        ex = machines.LocalExecutor({"kind": "local"}, {**CFG, "worker_lifetime_watchdog": True}, rec)
        with self.assertRaisesRegex(machines.LaunchRefused, "neither a timeout that accepts -k nor perl"):
            ex.start("r1", "o/r", "JIT")

    def test_watchdog_stays_off_by_default(self):
        self.assertIsNone(machines.worker_lifetime_seconds({"max_job_seconds": 60}))
        self.assertIsNone(machines.worker_lifetime_seconds({"worker_lifetime_watchdog": False}))


class ForcedClientTermination(unittest.TestCase):
    """A real local `sleep` stands in for a hung launch client. Nothing talks to a container engine."""

    def test_terminate_launch_ends_and_reaps_the_tracked_client(self):
        name = "r-hung"
        # Registered before the launch: if the client starts but is not marked pending, the assertion below fails and
        # this cleanup still ends it.
        self.addCleanup(lambda: [_end_tracked_client(name, p) for p in list(machines._LAUNCH_CLIENTS.get(name, ()))])
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        self.assertTrue(machines.launch_pending(name))
        process = machines._LAUNCH_CLIENTS[name][0]
        self.assertTrue(machines.terminate_launch(name, wait_s=5))
        self.assertIsNotNone(process.poll())  # reaped, not left a zombie
        self.assertFalse(machines.launch_pending(name))
        self.assertNotIn(name, machines._LAUNCH_CLIENTS)
        self.assertTrue(machines.terminate_launch(name))  # nothing left to end


    def test_sigterm_wait_is_not_stretched_by_a_wall_clock_step_back(self):
        """The wall clock steps back right after SIGTERM; the wait for SIGKILL must still end after `wait_s`."""
        import threading
        name = "r-ignores-term"
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        ready = os.path.join(tmp, "trap-installed")
        machines.attached_launch(machines._run, ["sh", "-c", f"trap '' TERM; : > {shlex.quote(ready)}; "
                                                             "while :; do sleep 0.05; done"], "", name=name)
        process = machines._LAUNCH_CLIENTS[name][0]

        self.addCleanup(_end_tracked_client, name, process)
        # SIGTERM must reach a client that ignores it, or the SIGTERM wait is never exercised.
        deadline = time.monotonic() + 5
        while not os.path.exists(ready) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(os.path.exists(ready), "the client did not install its TERM trap")
        wall = iter([1000.0])
        stepped_back = SimpleNamespace(time=lambda: next(wall, 0.0), monotonic=time.monotonic, sleep=time.sleep)
        result = []
        with mock.patch.object(machines, "time", stepped_back):
            worker = threading.Thread(target=lambda: result.append(machines.terminate_launch(name, wait_s=0.3)),
                                      daemon=True)
            worker.start()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "SIGKILL waited on the wall clock")
        self.assertEqual(result, [True])
        self.assertIsNotNone(process.poll())

    def test_terminate_launch_never_signals_a_client_already_reaped(self):
        # Its monitor reaped it before the copy of the tracked list was used: the group ID may now be someone else's.
        name = "r-reaped"
        process = subprocess.Popen(["true"])
        process.wait()
        machines._LAUNCH_CLIENTS[name] = [process]
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
        with mock.patch.object(machines.os, "killpg") as killpg:
            self.assertTrue(machines.terminate_launch(name, wait_s=0.2))
        killpg.assert_not_called()

    def test_before_signal_can_stop_termination_before_any_signal(self):
        name = "r-drain-before-signal"
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        process = machines._LAUNCH_CLIENTS[name][0]
        self.addCleanup(machines.terminate_launch, name, 2)
        calls = []
        with mock.patch.object(machines.os, "killpg") as killpg:
            self.assertFalse(machines.terminate_launch(name, wait_s=2,
                                                       before_signal=lambda: calls.append(1) or False))
        killpg.assert_not_called()
        self.assertEqual(calls, [1])
        self.assertIsNone(process.poll())
        self.assertTrue(machines.launch_pending(name))

    def test_a_client_that_exited_unreaped_is_not_signalled_and_not_claimed(self):
        # It exited on its own (its monitor has not reaped it yet): that exit was not caused by this termination.
        name = "r-exited-unreaped"
        process = subprocess.Popen(["sh", "-c", "exit 3"], start_new_session=True)
        process.cipool_reap_lock = __import__("threading").Lock()
        machines._LAUNCH_CLIENTS[name] = [process]
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
        self.addCleanup(process.wait)
        deadline = time.time() + 5
        while not machines._leader_exited(process) and time.time() < deadline:
            time.sleep(0.02)
        claimed = []
        with mock.patch.object(machines.os, "killpg") as killpg:
            self.assertTrue(machines.terminate_launch(name, wait_s=0.2, before_signal=lambda: claimed.append(1) or True))
        killpg.assert_not_called()
        self.assertEqual(claimed, [])


class LaunchGate(unittest.TestCase):
    """A real local shell is the launch client. Nothing talks to a container engine."""

    def test_the_command_gets_the_payload_only_after_on_spawn_and_without_the_gate_line(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        out = os.path.join(tmp, "stdin")
        order = []
        machines.attached_launch(machines._run, ["sh", "-c", f"cat > {shlex.quote(out)}"], "SYNTHETICJIT\n", name="r-gate",
                                 on_spawn=lambda _open_gate: order.append(os.path.exists(out)))
        deadline = time.time() + 5
        while machines.launch_pending("r-gate") and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(machines.launch_pending("r-gate"), "the launch monitor did not release its pending mark")
        self.assertEqual(order, [False], "the command had not started when on_spawn ran")
        with open(out) as f:
            self.assertEqual(f.read(), "SYNTHETICJIT\n")

    def test_a_failing_on_spawn_stops_the_client_before_the_command_runs(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        marker = os.path.join(tmp, "ran")

        def fail(_open_gate):
            raise OSError("cannot record the client")
        with self.assertRaises(OSError):
            machines.attached_launch(machines._run, ["sh", "-c", f": > {shlex.quote(marker)}"], "JIT\n", name="r-gate-fail",
                                     on_spawn=fail)
        deadline = time.time() + 5
        while machines.launch_pending("r-gate-fail") and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(machines.launch_pending("r-gate-fail"))
        self.assertFalse(os.path.exists(marker))


    def test_an_exit_after_a_post_gate_error_is_reported_before_the_mark_is_released(self):
        # Fluffle on 29b4be0: with no thread to watch the client, the synchronous fallback reaped it and released the
        # pending mark without reporting when it exited. The report (reaped=True) is not a failure: the raised error is.
        import threading
        name = "r-gate-reaped"
        reports = []
        with mock.patch.object(machines.threading, "Thread", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaisesRegex(RuntimeError, "can't start new thread"):
                machines.attached_launch(machines._run, ["sleep", "60"], "", name=name,
                                         on_failure=lambda *a, **k: reports.append(("failure", a, k)),
                                         on_exit=lambda **k: reports.append((k, machines.launch_pending(name))))
        self.assertEqual(reports, [({"reaped": True, "refused": False}, True)])
        self.assertFalse(machines.launch_pending(name))

    def test_a_client_stopped_before_the_gate_opened_reports_no_exit(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        reports = []

        def refuse(_open_gate):
            raise RuntimeError("admission withdrawn")
        with self.assertRaises(RuntimeError):
            machines.attached_launch(machines._run, ["sh", "-c", "exit 0"], "JIT\n", name="r-gate-pre",
                                     on_spawn=refuse, on_exit=lambda **k: reports.append(k))
        deadline = time.monotonic() + 5
        while machines.launch_pending("r-gate-pre") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(machines.launch_pending("r-gate-pre"))
        self.assertEqual(reports, [], "nothing started, so there is no exit to date a window from")

    def test_a_payload_larger_than_the_pipe_buffer_reaches_the_command_intact_on_each_shell(self):
        """REAL SHELL: each POSIX shell found on this host runs the gate, and `cat` records what the command received.
        Fluffle question on 29b4be0: could the gate's `read` consume payload bytes past the gate line?"""
        shells = [path for path in ("/bin/sh", "/bin/dash", "/bin/bash", "/bin/ksh", "/bin/zsh", "/bin/busybox",
                                    "/usr/bin/dash", "/usr/bin/bash", "/usr/bin/busybox") if os.path.exists(path)]
        self.assertTrue(shells)
        payload = "".join(chr(ord("A") + i % 26) for i in range(256 * 1024 + 1)) + "\n"
        for shell in shells:
            with self.subTest(shell=shell):
                tmp = tempfile.mkdtemp()
                self.addCleanup(shutil.rmtree, tmp, True)
                out = os.path.join(tmp, "stdin")
                gate = ((shell, "sh") if shell.endswith("busybox") else (shell,)) + machines.LAUNCH_GATE[1:]
                name = "r-gate-big-" + os.path.basename(shell)
                with mock.patch.object(machines, "LAUNCH_GATE", gate):
                    machines.attached_launch(machines._run, ["sh", "-c", f"cat > {shlex.quote(out)}"], payload,
                                             name=name)
                deadline = time.monotonic() + 10
                while machines.launch_pending(name) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(machines.launch_pending(name))
                with open(out) as f:
                    self.assertEqual(f.read(), payload)


class ClientTerminationWithoutWaitid(unittest.TestCase):
    """A real local `sleep` is the hung launch client, on a platform without os.waitid (macOS before Python 3.13)."""

    def start_client(self, name):
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=name)
        process = machines._LAUNCH_CLIENTS[name][0]
        # Checked cleanup: no group signal once the client is reaped (its group ID may belong to another group), and a
        # failure is reported instead of clearing the tracking of a client whose reap is unconfirmed.
        self.addCleanup(_end_tracked_client, name, process)
        return process

    def test_teardown_sends_no_group_signal_after_the_client_was_reaped(self):
        name = "r-no-waitid-teardown"
        with mock.patch.object(machines.os, "waitid", side_effect=AttributeError, create=True):
            process = self.start_client(name)
            self.assertTrue(machines.terminate_launch(name, wait_s=2))
        self.assertIsNotNone(process.returncode)
        # The group ID may now belong to an unrelated group: the fixture's own teardown must not signal it.
        with mock.patch.object(machines.os, "killpg") as killpg:
            self.doCleanups()
        killpg.assert_not_called()

    def test_termination_is_not_kept_waiting_behind_the_monitor(self):
        import threading
        name = "r-no-waitid"
        with mock.patch.object(machines.os, "waitid", side_effect=AttributeError, create=True):
            process = self.start_client(name)
            time.sleep(0.5)  # the monitor is now waiting for the client
            ended = []
            worker = threading.Thread(target=lambda: ended.append(machines.terminate_launch(name, wait_s=2)),
                                      daemon=True)
            worker.start()
            worker.join(8)
            self.assertFalse(worker.is_alive(), "terminate_launch blocked behind the monitor's wait")
        self.assertEqual(ended, [True])
        self.assertIsNotNone(process.returncode)

    def test_a_member_that_outlives_sigterm_is_killed_before_the_leader_is_reaped(self):
        # Fluffle review of 752216c: the leader (the launch shell) exits on SIGTERM while a member that ignores it (a
        # runtime CLI that proxies the signal) keeps going. The exit check must not reap the leader before SIGKILL.
        name = "r-no-waitid-survivor"
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        pid_file = os.path.join(tmp, "member")
        member = f"trap '' TERM; echo $$ > {shlex.quote(pid_file)}; exec sleep 60"
        process = subprocess.Popen(["sh", "-c", f"sh -c {shlex.quote(member)} & wait"], start_new_session=True)
        process.cipool_reap_lock = __import__("threading").Lock()
        machines._LAUNCH_CLIENTS[name] = [process]
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
        self.addCleanup(lambda: process.returncode is None and (process.kill(), process.wait()))
        deadline = time.monotonic() + 5
        while not (os.path.exists(pid_file) and os.path.getsize(pid_file)) and time.monotonic() < deadline:
            time.sleep(0.02)
        with open(pid_file) as f:
            member_pid = int(f.read())
        # CodeRabbit and Fluffle on 29b4be0: the leader is reaped before teardown (by terminate_launch, or by the
        # cleanup above), so its session ID can be reused and a sweep of that session could kill unrelated processes.
        # The only other process is this member, so it is held by its own identity (PID and start time) instead.
        member_start = machines.process_start(member_pid)
        self.assertIsNotNone(member_start)
        self.addCleanup(_kill_member, member_pid, member_start)
        with mock.patch.object(machines.os, "waitid", side_effect=AttributeError, create=True):
            self.assertTrue(machines.terminate_launch(name, wait_s=1))
        self.assertIsNotNone(process.returncode)
        # Zombie-aware (Fluffle review of 6f734f6): where nothing reaps orphans, the killed member can stay a zombie,
        # which has exited. Only a live member counts as a survivor.
        deadline = time.monotonic() + 5
        while _member_alive(member_pid, member_start) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(_member_alive(member_pid, member_start), "a member of the launch outlived the forced stop")

    def test_the_group_signals_are_sent_while_the_leader_is_unreaped(self):
        name = "r-no-waitid-kill"
        sent = []
        real_killpg = os.killpg

        def record(pgid, sig):
            sent.append((sig, process.returncode))
            return real_killpg(pgid, sig)
        # Tracked directly, with no monitor thread, so only terminate_launch's own exit check can reap it.
        process = subprocess.Popen(["sleep", "60"], start_new_session=True)
        process.cipool_reap_lock = __import__("threading").Lock()
        machines._LAUNCH_CLIENTS[name] = [process]
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
        self.addCleanup(process.wait)
        self.addCleanup(lambda: process.returncode is None and process.kill())
        with mock.patch.object(machines.os, "waitid", side_effect=AttributeError, create=True), \
                mock.patch.object(machines.os, "killpg", side_effect=record):
            self.assertTrue(machines.terminate_launch(name, wait_s=2))
        self.assertIsNotNone(process.returncode)
        # SIGTERM ended the leader, and the exit check left it unreaped, so it still held the group ID when SIGKILL
        # went to the group. It is reaped only after that.
        self.assertEqual(sent, [(signal.SIGTERM, None), (signal.SIGKILL, None)])

    def test_a_slow_exit_probe_is_bounded_by_the_time_left_in_the_sigterm_wait(self):
        # Fluffle review of 6f734f6: without os.waitid the exit check runs ps, which had its own 5 s timeout. A ps that
        # hangs stretched the SIGTERM wait past the bound the engine's fence assumes.
        name = "r-no-waitid-slow-ps"
        sent = []
        real_killpg, real_run = os.killpg, subprocess.run

        def record(pgid, sig):
            # Whether the client still ran (it ignored SIGTERM), read without reaping it and without the stalled ps.
            state = real_run(["ps", "-o", "stat=", "-p", str(process.pid)], capture_output=True, text=True, timeout=5)
            alive = state.returncode == 0 and not state.stdout.strip().startswith("Z")
            sent.append((sig, time.monotonic(), alive))
            return real_killpg(pgid, sig)

        def hung_ps(cmd, *args, **kwargs):
            if cmd[0] == "ps":
                time.sleep(kwargs["timeout"])
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return real_run(cmd, *args, **kwargs)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        ready = os.path.join(tmp, "trap-installed")
        # The ignored disposition survives exec, so `sleep` itself ignores SIGTERM.
        process = subprocess.Popen(["sh", "-c", f"trap '' TERM; : > {shlex.quote(ready)}; exec sleep 60"],
                                   start_new_session=True)
        process.cipool_reap_lock = __import__("threading").Lock()
        machines._LAUNCH_CLIENTS[name] = [process]
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
        self.addCleanup(process.wait)
        self.addCleanup(lambda: process.returncode is None and process.kill())
        # CodeRabbit on 29b4be0: a fixed 0.2 s sleep let a busy host deliver SIGTERM before the trap, and the test then
        # measured a client that died at once. Wait, bounded, for the child to say the trap is installed.
        deadline = time.monotonic() + 5
        while not os.path.exists(ready) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(os.path.exists(ready), "the client did not install its TERM trap")
        wait_s = 0.5
        with mock.patch.object(machines.os, "waitid", side_effect=AttributeError, create=True), \
                mock.patch.object(machines.os, "killpg", side_effect=record), \
                mock.patch.object(machines.subprocess, "run", side_effect=hung_ps):
            self.assertTrue(machines.terminate_launch(name, wait_s=wait_s))
        self.assertEqual([sig for sig, _, _ in sent], [signal.SIGTERM, signal.SIGKILL])
        self.assertTrue(sent[1][2], "the client ignored SIGTERM, so SIGKILL was what ended it")
        self.assertLess(sent[1][1] - sent[0][1], wait_s + 0.5, "the exit probe outlasted the SIGTERM wait")


class SessionMembers(unittest.TestCase):
    def test_a_zombie_is_not_a_live_session_member(self):
        # Linux keeps an unreaped process's session ID readable; macOS refuses getsid for it. Model the Linux case.
        process = subprocess.Popen(["true"], start_new_session=True)
        self.addCleanup(process.wait)
        deadline = time.time() + 5
        while dict(_process_states()).get(process.pid) != "Z" and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(dict(_process_states()).get(process.pid), "Z")
        real_getsid = os.getsid
        with mock.patch.object(os, "getsid", side_effect=lambda pid: process.pid if pid == process.pid else real_getsid(pid)):
            self.assertEqual(_session_members(process.pid), [])


class TestHelpers(unittest.TestCase):
    """Fluffle review of 5a79bd9: the cleanup helpers themselves."""

    def test_process_states_skips_a_stat_whose_name_is_not_utf8(self):
        with tempfile.TemporaryDirectory() as proc:
            for pid, stat in (("11", b"11 (bad\xff\xfename) S 1 1"), ("12", b"12 (a) b) Z 1 1"), ("self", b"x")):
                os.mkdir(os.path.join(proc, pid))
                with open(os.path.join(proc, pid, "stat"), "wb") as f:
                    f.write(stat)
            self.assertEqual(sorted(_process_states(proc)), [(11, "S"), (12, "Z")])

    def test_tracked_client_cleanup_sends_no_group_signal_after_the_client_was_reaped(self):
        import threading
        name = "r-cleanup-reaped"
        process = subprocess.Popen(["true"], start_new_session=True)
        process.wait()  # reaped: its group ID may now be someone else's
        machines._LAUNCH_CLIENTS[name] = [process]
        machines._PENDING_LAUNCHES[name] = 1
        # Its monitor releases the mark late, after tracked termination has given up.
        late_monitor = threading.Timer(0.3, machines._PENDING_LAUNCHES.pop, (name, None))
        with mock.patch.object(machines.os, "killpg") as killpg, mock.patch.object(os, "killpg", killpg), \
                mock.patch.object(machines, "terminate_launch", return_value=False):
            late_monitor.start()
            _end_tracked_client(name, process)
        late_monitor.join()
        killpg.assert_not_called()
        self.assertNotIn(name, machines._LAUNCH_CLIENTS)
        self.assertNotIn(name, machines._PENDING_LAUNCHES)

    def test_tracked_client_cleanup_fails_while_the_client_is_not_confirmed_reaped(self):
        # Fluffle review of 6f734f6: the fallback killed the client and cleared its tracking at once, without waiting
        # for the reap its monitor confirms by releasing the pending mark.
        name = "r-cleanup-unconfirmed"
        process = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(lambda: process.returncode is None and process.kill())
        process.cipool_reap_lock = __import__("threading").Lock()
        machines._LAUNCH_CLIENTS[name] = [process]
        machines._PENDING_LAUNCHES[name] = 1  # a monitor that never releases it
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, name, None)
        self.addCleanup(machines._PENDING_LAUNCHES.pop, name, None)
        with mock.patch.object(machines, "terminate_launch", return_value=False):
            with self.assertRaises(AssertionError):
                _end_tracked_client(name, process, timeout=0.3)
        self.assertIsNotNone(process.returncode, "the client itself was killed and reaped")
        self.assertIn(name, machines._PENDING_LAUNCHES, "tracking is kept while the reap is unconfirmed")

    def test_a_failed_process_scan_is_an_error_not_an_empty_session(self):
        # Fluffle on bd52b0e: with no /proc, a `ps` that failed with no output read as "no processes", so cleanup
        # could report success while a watchdog still ran.
        calls = []

        def failed_ps(cmd, **kwargs):
            calls.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(cmd, 1, "", "ps: failed")
        with mock.patch.object(subprocess, "run", side_effect=failed_ps), \
                mock.patch.object(os.path, "isdir", return_value=False):  # no /proc, as on macOS
            with self.assertRaises(RuntimeError):
                _process_states(timeout=2)
            with self.assertRaises(RuntimeError):
                _end_session(1, timeout=3)
        self.assertEqual(calls[0], 2, "the scan is bounded by the caller's budget")
        self.assertLessEqual(calls[1], 3)

    def test_waiting_for_a_session_to_empty_bounds_each_scan_by_the_time_left(self):
        # CodeRabbit on 29b4be0: the first scan used its own 10 s ps timeout, so a stalled ps held a 1 s wait for 10 s.
        def stalled_ps(cmd, **kwargs):
            time.sleep(kwargs["timeout"])
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        started = time.monotonic()
        with mock.patch.object(subprocess, "run", side_effect=stalled_ps), \
                mock.patch.object(os.path, "isdir", return_value=False):  # no /proc, as on macOS
            with self.assertRaises(subprocess.TimeoutExpired):
                _wait_session_exit(self, 1, timeout=1)
        self.assertLess(time.monotonic() - started, 3, "a scan outlasted the caller's deadline")

    def test_a_refused_process_handle_falls_back_to_the_membership_recheck(self):
        # CodeRabbit on bd52b0e: pidfd_open failing with ENOSYS (or EPERM) does not mean the process exited.
        member = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(member.wait)
        self.addCleanup(lambda: member.poll() is None and member.kill())
        with mock.patch.object(os, "pidfd_open", create=True, side_effect=OSError(errno.ENOSYS, "not supported")):
            _kill_session_member(member.pid, member.pid)
        self.assertEqual(member.wait(timeout=5), -signal.SIGKILL)
        # A process that has exited (ESRCH) is left alone, and nothing else is signalled.
        with mock.patch.object(os, "pidfd_open", create=True, side_effect=OSError(errno.ESRCH, "gone")), \
                mock.patch.object(os, "kill") as kill:
            _kill_session_member(member.pid, member.pid)
        kill.assert_not_called()

    def test_a_launch_session_id_stays_reserved_until_cleanup_has_scanned_it(self):
        # Fluffle on bd52b0e: cleanup scanned by the leader's PID after that leader had been reaped, so a new session
        # given the same PID could have been scanned and killed.
        result = _launch(self, ["sh", "-c", "exit 3"], timeout=20)
        self.assertEqual(result.returncode, 3)
        # CodeRabbit on 29b4be0: checked inside each scan, not only before and after teardown, which would also pass if
        # teardown reaped the anchor right before scanning.
        unreaped_during_scan = []
        real_members = _session_members

        def scan(sid, timeout=10):
            unreaped_during_scan.append(machines.process_alive(result.sid))
            return real_members(sid, timeout=timeout)
        with mock.patch(f"{__name__}._session_members", side_effect=scan):
            self.doCleanups()
        self.assertTrue(unreaped_during_scan, "cleanup scanned the session")
        self.assertTrue(all(unreaped_during_scan), "the session leader was reaped before cleanup scanned it")
        self.assertFalse(machines.process_alive(result.sid), "cleanup reaps the session leader after its scan")

    def test_session_cleanup_does_not_signal_a_pid_that_left_the_session(self):
        # Fluffle review of 6f734f6: the member list is a snapshot. A PID from it that now belongs to a process outside
        # the session (exited, then reused) must not be signalled.
        unrelated = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(unrelated.wait)
        self.addCleanup(unrelated.kill)
        sid = 1  # not the unrelated process's session (its own)
        stale = iter([[unrelated.pid]])
        with mock.patch(f"{__name__}._session_members", side_effect=lambda _sid, timeout=None: next(stale, [])):
            self.assertTrue(_end_session(sid))
        self.assertIsNone(unrelated.poll(), "a process outside the session was signalled")


class LaunchTeardown(unittest.TestCase):
    """SIMULATED: a fake bounding tool that, like GNU timeout, runs the call in its own process group."""

    def test_teardown_ends_a_blocked_runtime_call_in_another_process_group(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "docker"), "w") as f:
            f.write("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n[ \"$1\" = ps ] && sleep 60\nexit 1\n")
        with open(os.path.join(tmp, "timeout"), "w") as f:
            # The interpreter running the tests stands in for GNU timeout's own process group: no Perl needed.
            f.write(f"#!/bin/sh\nshift 3\nexec {shlex.quote(sys.executable)} -c "
                    "'import os, sys; os.setpgid(0, 0); os.execvp(sys.argv[1], sys.argv[1:])' \"$@\"\n")
        for tool in ("docker", "timeout"):
            os.chmod(os.path.join(tmp, tool), 0o755)
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60,
                                              late_create_s=2, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        result = _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        calls = os.path.join(tmp, "calls")
        deadline = time.time() + 10
        while time.time() < deadline:
            if os.path.exists(calls):
                with open(calls) as f:
                    if "ps" in f.read().split():
                        break
            time.sleep(0.1)
        blocked = [pid for pid in _session_members(result.sid) if os.getpgid(pid) != result.sid]
        self.assertTrue(blocked, "the bounded ps runs in its own process group")
        self.assertTrue(_end_session(result.sid))
        self.assertEqual(_session_members(result.sid), [])


class KubernetesPendingMark(unittest.TestCase):
    """SIMULATED: a fake kubectl client process. No cluster is contacted."""

    def test_launch_registers_a_mark_by_runner_name_until_the_client_exits(self):
        import io, threading, time
        from cipool import kubernetes as k8s
        name = "cipool-cluster-a-0123456789abcdef"
        done = threading.Event()

        class Client:
            def __init__(self):
                self.stdin = io.BytesIO()

            def wait(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired("kubectl", timeout)
                done.wait(10)
                return 0

            def poll(self):  # the monitor's fallback where it cannot wait without reaping (no real PID here)
                return 0 if done.is_set() else None

        spec = k8s.validate_worker("cluster-a", {"kubeconfig": "/etc/cipool/kubeconfig", "context": "runners",
                                                 "namespace": "cipool-runners", "slots": 2,
                                                 "requests": {"cpu": "1", "memory": "2Gi"},
                                                 "limits": {"memory": "4Gi"}, "arch": "arm64"})
        worker = {"name": "cluster-a", "kind": "kubernetes", "backend": json.dumps(spec)}
        backend = machines.executor_for(worker, CFG, machines._run)
        try:
            with mock.patch.object(machines.subprocess, "Popen", return_value=Client()) as popen:
                backend.start(name, "o/r", "SYNTHETICJIT")
            self.assertNotIn("SYNTHETICJIT", " ".join(popen.call_args.args[0]))
            self.assertTrue(machines.launch_pending(name))  # the attached client is alive
            done.set()
            deadline = time.time() + 5
            while machines.launch_pending(name) and time.time() < deadline:
                time.sleep(0.02)
            self.assertFalse(machines.launch_pending(name))  # released after the client exited
        finally:
            done.set()
            machines._PENDING_LAUNCHES.pop(name, None)



class LifecycleFollowups(unittest.TestCase):
    """SIMULATED: fake runtime and `timeout` scripts, real POSIX sh and perl. No container engine or SSH."""

    def tool_dir(self, docker_script):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "docker")
        with open(path, "w") as f:
            f.write(docker_script)
        os.chmod(path, 0o755)
        return tmp

    @staticmethod
    def lines(path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().split()

    def test_bound_fails_instead_of_running_unbounded_when_perl_cannot_fork(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "NoFork.pm"), "w") as f:
            f.write("package NoFork; BEGIN { *CORE::GLOBAL::fork = sub { return undef }; } 1;\n")
        marker = os.path.join(tmp, "ran")
        with open(os.path.join(tmp, "timeout"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")  # no usable timeout, so b() uses perl
        with open(os.path.join(tmp, "docker"), "w") as f:
            f.write(f"#!/bin/sh\n: > {shlex.quote(marker)}\n")
        for tool in ("timeout", "docker"):
            os.chmod(os.path.join(tmp, tool), 0o755)
        perl = shutil.which("perl")
        if perl is None:
            self.skipTest("perl is required to exercise the fallback")
        os.symlink(perl, os.path.join(tmp, "perl"))
        env = {"PATH": tmp, "PERL5LIB": tmp, "PERL5OPT": "-MNoFork"}
        result = subprocess.run(["/bin/sh", "-c", machines.BOUND + "; b docker ps"], env=env,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 124)
        self.assertFalse(os.path.exists(marker), "the runtime call never runs without its alarm")

    def test_runtime_exit_86_is_not_reported_as_the_preflight_refusal(self):
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "[ \"$1\" = run ] && exit 86\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60,
                                              late_create_s=1, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        result = _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        self.assertIn("run", self.lines(os.path.join(tmp, "calls")))
        self.assertEqual(result.returncode, 1)

    def test_86_is_a_refusal_only_for_a_launch_with_the_preflight(self):
        plain = machines.LocalExecutor({"kind": "local"}, CFG, Recorder(res(machines.NO_BOUND_EXIT)))
        with self.assertRaises(RuntimeError) as caught:
            plain.start("r1", "o/r", "JIT")
        self.assertNotIsInstance(caught.exception, machines.LaunchRefused)

        def delayed(refusal_exit):
            p = mock.MagicMock()
            p.stdin = mock.MagicMock()
            p.wait.side_effect = [subprocess.TimeoutExpired("docker", 0.2), machines.NO_BOUND_EXIT]
            reports = []
            with mock.patch.object(machines.subprocess, "Popen", return_value=p), \
                    mock.patch.object(machines.threading, "Thread") as thread:
                thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
                machines.attached_launch(machines._run, ["sh", "-c", "x"], "JIT\n", name="r-86",
                                         on_failure=lambda code, refused=False: reports.append((code, refused)),
                                         refusal_exit=refusal_exit)
            return reports
        self.assertEqual(delayed(None), [(machines.NO_BOUND_EXIT, False)])
        self.assertEqual(delayed(machines.NO_BOUND_EXIT), [(machines.NO_BOUND_EXIT, True)])

    def test_delayed_failure_is_reported_before_the_pending_mark_is_released(self):
        p = mock.MagicMock()
        p.stdin = mock.MagicMock()
        p.wait.side_effect = [subprocess.TimeoutExpired("docker", 0.2), 1]
        seen = []
        try:
            with mock.patch.object(machines.subprocess, "Popen", return_value=p), \
                    mock.patch.object(machines.threading, "Thread") as thread:
                thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
                machines.attached_launch(machines._run, ["sh", "-c", "x"], "JIT\n", name="r-order",
                                         on_failure=lambda code: seen.append(machines.launch_pending("r-order")))
            self.assertEqual(seen, [True])
            self.assertFalse(machines.launch_pending("r-order"))
        finally:
            machines._PENDING_LAUNCHES.pop("r-order", None)

    def test_watchdog_stays_one_poll_past_its_absence_window(self):
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "[ \"$1\" = run ] && exit 1\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60,
                                              late_create_s=2, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        result = _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        _wait_session_exit(self, result.sid, timeout=15)  # the watchdog exited; it is not just quiet
        settled = self.lines(os.path.join(tmp, "calls"))
        # Empty reads one poll apart: stand-down needs late + two polls of count, so late + one poll of time.
        self.assertEqual(settled.count("ps"), 4)
        self.assertNotIn("rm", settled)

    def test_deadline_is_checked_again_right_after_a_runtime_read(self):
        # The deadline (2 s) passes while the first read (3 s) runs, and the poll is 60 s: without the re-check, removal
        # would wait out the poll after the deadline.
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "case \"$1\" in run) exit 1 ;; ps) sleep 3 ;; esac\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 2,
                                              late_create_s=600, poll_s=60)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        calls = os.path.join(tmp, "calls")
        deadline = time.time() + 12
        while time.time() < deadline and "rm" not in self.lines(calls):
            time.sleep(0.1)
        self.assertIn("rm", self.lines(calls))

    def test_watchdog_does_not_remove_a_name_it_just_confirmed_absent(self):
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "[ \"$1\" = run ] && exit 1\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 1,
                                              late_create_s=30, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        time.sleep(6)
        calls = self.lines(os.path.join(tmp, "calls"))
        self.assertEqual(calls.count("rm"), 1, "removed once at the deadline, then only observed")
        self.assertGreaterEqual(calls.count("ps"), 3, "it kept reading the runtime")

    def test_deadline_that_passes_during_the_last_read_is_honoured_before_stand_down(self):
        # Each read takes 3 s, the threshold is reached on the second empty read, and the 6 s deadline passes while
        # that read runs. Stand-down must wait for the deadline's removal.
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "case \"$1\" in run) exit 1 ;; ps) sleep 3 ;; esac\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 6,
                                              late_create_s=0, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        calls = os.path.join(tmp, "calls")
        deadline = time.time() + 15
        while time.time() < deadline and "rm" not in self.lines(calls):
            time.sleep(0.1)
        self.assertIn("rm", self.lines(calls))

    def test_absence_count_restarts_after_the_deadline_removal(self):
        # Fluffle review of 5a79bd9. The launch fails at once, so empty reads accumulate before the 3 s deadline. Absence
        # read before the removal must not count: stand-down needs the whole window (late + 2 polls of count) after it.
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "[ \"$1\" = run ] && exit 1\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 3,
                                              late_create_s=4, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        result = _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=20)
        _wait_session_exit(self, result.sid, timeout=25)
        calls = self.lines(os.path.join(tmp, "calls"))
        self.assertEqual(calls.count("rm"), 1)
        before, after = calls[:calls.index("rm")], calls[calls.index("rm") + 1:]
        self.assertGreaterEqual(before.count("ps"), 1, "absence was already being counted before the deadline")
        # One read confirms the removal; then the full window: 4 + 2 polls of count, one per read.
        self.assertGreaterEqual(after.count("ps"), 1 + 6)

    # A `kill` function that logs every signal it sends (not the `kill -0` probes) and then sends it. The launch shell
    # defines it; the fake `sh` below defines it again for a watchdog started as a fresh `sh -c`.
    KILL_LOG = ("kill() { [ \"$1\" = -0 ] || echo \"kill $*\" >> \"$FAKE_DOCKER_DIR/kills\"; command kill \"$@\"; }")

    def test_the_deadline_does_not_depend_on_a_child_pid_that_can_be_reused(self):
        # CodeRabbit on 29b4be0: the deadline was a `sleep` child probed with `kill -0`. Once the shell reaped it, the OS
        # could give its PID to another process, the probe kept succeeding and the deadline never fired. A `sleep` for
        # the deadline that never ends stands in for that reused PID: the probe sees it alive for as long as it runs.
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\n"
                            "[ \"$1\" = run ] && exit 1\nexit 0\n")
        with open(os.path.join(tmp, "sleep"), "w") as f:
            f.write("#!/bin/sh\n[ \"$1\" = 2 ] && exec /bin/sleep 600\nexec /bin/sleep \"$@\"\n")
        with open(os.path.join(tmp, "sh"), "w") as f:
            f.write("#!/bin/sh\n[ \"$1\" = -c ] || exec /bin/sh \"$@\"\nbody=$2; shift 2\n"
                    f"exec /bin/sh -c {shlex.quote(self.KILL_LOG)}'; '\"$body\" \"$@\"\n")
        for tool in ("sleep", "sh"):
            os.chmod(os.path.join(tmp, tool), 0o755)
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 2,
                                              late_create_s=30, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        _launch(self, ["/bin/sh", "-c", self.KILL_LOG + "; " + cmd], input="JIT\n", text=True, env=env, timeout=20)
        calls = os.path.join(tmp, "calls")
        deadline = time.monotonic() + 12
        while "rm" not in self.lines(calls) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIn("rm", self.lines(calls), "the deadline waited on a child PID instead of the clock")
        # With no timer child there is nothing to cancel: the watchdog never signals any PID.
        self.assertEqual(self.lines(os.path.join(tmp, "kills")), [])

    def test_a_worker_whose_date_cannot_print_epoch_seconds_is_refused_before_anything_starts(self):
        tmp = self.tool_dir("#!/bin/sh\necho \"$1\" >> \"$FAKE_DOCKER_DIR/calls\"\nexit 0\n")
        with open(os.path.join(tmp, "date"), "w") as f:
            f.write("#!/bin/sh\necho '%s'\n")  # a date without %s support prints the format back
        os.chmod(os.path.join(tmp, "date"), 0o755)
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        refused = subprocess.run(["/bin/sh", "-c", cmd], input="JIT\n", text=True, env=env, capture_output=True,
                                 timeout=10)
        self.assertEqual(refused.returncode, machines.NO_BOUND_EXIT)
        self.assertIn("cannot print epoch seconds", refused.stderr)
        self.assertEqual(self.lines(os.path.join(tmp, "calls")), [], "nothing is started")

    def test_watchdog_waits_for_process_group_setup_before_run(self):
        perl = shutil.which("perl", path="/usr/bin:/bin")
        if not perl:
            self.skipTest("perl is required to separate the watchdog")
        tmp = self.tool_dir("#!/bin/sh\n[ \"$1\" != run ] || test -e \"$FAKE_DOCKER_DIR/ready\"\n")
        wrapper = os.path.join(tmp, "perl")
        with open(wrapper, "w") as f:
            f.write("#!/bin/sh\ncase \"$2\" in *setpgrp*) sleep 1; : > \"$FAKE_DOCKER_DIR/ready\" ;; esac\n"
                    f"exec {shlex.quote(perl)} \"$@\"\n")
        os.chmod(wrapper, 0o755)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60,
                                              late_create_s=1, poll_s=1)
        result = _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=15)
        self.assertEqual(result.returncode, 0)

    def test_stalled_watchdog_setup_times_out_without_launching_the_runtime(self):
        tmp = self.tool_dir("#!/bin/sh\necho run >> \"$FAKE_DOCKER_DIR/calls\"\n")
        wrapper = os.path.join(tmp, "perl")
        with open(wrapper, "w") as f:
            f.write("#!/bin/sh\n[ \"$2\" = 1 ] || exec sleep 60\n")
        os.chmod(wrapper, 0o755)
        timeout = shutil.which("timeout", path="/usr/bin:/bin")
        if not timeout or subprocess.run([timeout, "-k", "1", "1", "true"]).returncode:
            self.skipTest("requires a timeout with -k")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60)
        # Shorten the real timeout for this fixture. The producer outlives the read.
        cmd = cmd.replace("timeout -k 5 30", "timeout -k 1 1")
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        result = _launch(self, ["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=10)
        self.assertEqual(result.returncode, machines.NO_BOUND_EXIT)
        self.assertEqual(self.lines(os.path.join(tmp, "calls")), [])

    def test_failed_watchdog_setup_refuses_before_run(self):
        tmp = self.tool_dir("#!/bin/sh\necho run >> \"$FAKE_DOCKER_DIR/calls\"\n")
        wrapper = os.path.join(tmp, "perl")
        with open(wrapper, "w") as f:
            f.write("#!/bin/sh\n[ \"$2\" = 1 ]\n")  # Probe succeeds, process group setup fails.
        os.chmod(wrapper, 0o755)
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 60)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        result = subprocess.run(["sh", "-c", cmd], input="JIT\n", text=True, env=env, timeout=10)
        self.assertEqual(result.returncode, machines.NO_BOUND_EXIT)
        self.assertEqual(self.lines(os.path.join(tmp, "calls")), [])

    def test_a_forced_stop_of_the_launch_group_leaves_the_watchdog_armed(self):
        # Fluffle on bd52b0e: terminate_launch signals the launch client's process group. The watchdog must not be in
        # it, or a container the runtime creates after the forced stop gets no worker-side deadline.
        if shutil.which("perl") is None:
            self.skipTest("perl puts the watchdog in its own process group")
        tmp = self.tool_dir("#!/bin/sh\nd=\"$FAKE_DOCKER_DIR\"\necho \"$1\" >> \"$d/calls\"\ncase \"$1\" in\n"
                            "  run) exec sleep 60 ;;\n"
                            "  rm) if [ -e \"$d/created\" ]; then rm -f \"$d/created\"; echo removed >> \"$d/log\"; fi ;;\n"
                            "  ps) [ -e \"$d/created\" ] && echo abc123 ;;\nesac\nexit 0\n")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 3,
                                              late_create_s=30, poll_s=1)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "FAKE_DOCKER_DIR": tmp}
        # The launch shell leads its own session and group, as attached_launch starts it. It is reaped only after the
        # last scan of its session, so the session ID cannot be reused while cleanup scans it.
        process = subprocess.Popen(["sh", "-c", cmd], stdin=subprocess.PIPE, start_new_session=True, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait, 10)
        self.addCleanup(_end_session_or_fail, self, process.pid)
        process.stdin.write(b"JIT\n")
        process.stdin.close()
        calls = os.path.join(tmp, "calls")
        deadline = time.monotonic() + 10
        while "run" not in self.lines(calls) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("run", self.lines(calls))
        # The forced stop, as terminate_launch sends it: the whole group, while the leader is unreaped.
        os.killpg(process.pid, signal.SIGTERM)
        time.sleep(0.3)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        # The create request the client already sent lands after the stop.
        open(os.path.join(tmp, "created"), "w").close()
        log = os.path.join(tmp, "log")
        deadline = time.monotonic() + 15
        while "removed" not in self.lines(log) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIn("removed", self.lines(log), "the late container got no deadline after the forced stop")

    def test_without_perl_a_forced_stop_of_the_launch_group_also_ends_the_watchdog(self):
        # CodeRabbit on 29b4be0: a worker with a usable `timeout -k` but no perl passes the preflight, but nothing can move
        # its watchdog out of the launch's process group, so terminate_launch's group signal ends it too and a late
        # container then depends on controller cleanup. This pins that documented limit (docs/DOCKER.md).
        tmp = self.tool_dir("#!/bin/sh\nd=\"$FAKE_DOCKER_DIR\"\necho \"$1\" >> \"$d/calls\"\ncase \"$1\" in\n"
                            "  run) exec sleep 60 ;;\n"
                            "  rm) if [ -e \"$d/created\" ]; then rm -f \"$d/created\"; echo removed >> \"$d/log\"; fi ;;\n"
                            "  ps) [ -e \"$d/created\" ] && echo abc123 ;;\nesac\nexit 0\n")
        with open(os.path.join(tmp, "timeout"), "w") as f:
            f.write("#!/bin/sh\nshift 3; exec \"$@\"\n")  # accepts -k; runs the call in the caller's group
        os.chmod(os.path.join(tmp, "timeout"), 0o755)
        for tool in ("sh", "date", "sleep", "rm", "true"):
            os.symlink(shutil.which(tool, path="/usr/bin:/bin"), os.path.join(tmp, tool))
        env = {"PATH": tmp, "FAKE_DOCKER_DIR": tmp}
        self.assertNotEqual(subprocess.run(["sh", "-c", "command -v perl"], env=env).returncode, 0, "perl is hidden")
        cmd = machines.with_lifetime_watchdog("docker", "r1", "docker run -i --name r1 img", 2,
                                              late_create_s=30, poll_s=1)
        process = subprocess.Popen([os.path.join(tmp, "sh"), "-c", cmd], stdin=subprocess.PIPE, start_new_session=True,
                                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait, 10)  # reaped only after the session scan below
        self.addCleanup(_end_session_or_fail, self, process.pid)
        process.stdin.write(b"JIT\n")
        process.stdin.close()
        calls = os.path.join(tmp, "calls")
        deadline = time.monotonic() + 10
        while "run" not in self.lines(calls) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("run", self.lines(calls))
        members = _session_members(process.pid)

        def shares_the_group(pid):
            try:
                return os.getpgid(pid) == process.pid
            except ProcessLookupError:  # exited between the scan and the check: the poll process is gone, not a mismatch
                return True
        self.assertTrue(members and all(shares_the_group(pid) for pid in members),
                        "without perl the watchdog shares the launch's process group")
        os.killpg(process.pid, signal.SIGTERM)
        time.sleep(0.3)
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        open(os.path.join(tmp, "created"), "w").close()  # the create the client already sent lands after the stop
        time.sleep(4)  # past the 2 s deadline
        self.assertEqual(_session_members(process.pid), [], "the forced stop ended the watchdog with the launch")
        self.assertNotIn("removed", self.lines(os.path.join(tmp, "log")), "no worker-side deadline is left")

    def test_launch_client_identity_distinguishes_a_reused_pid(self):
        process = subprocess.Popen(["sleep", "30"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        start = machines.process_start(process.pid)
        self.assertIsNotNone(start)
        self.assertTrue(machines.launch_client_alive(process.pid, start))
        method = start.split(":", 1)[0]
        self.assertFalse(machines.launch_client_alive(process.pid, method + ":another-start"), "a reused PID")
        self.assertTrue(machines.launch_client_alive(process.pid, None), "unknown start keeps the reservation")
        self.assertTrue(machines.launch_client_alive(process.pid, "other-method:x"), "methods are not compared")
        process.kill()
        process.wait()
        self.assertFalse(machines.launch_client_alive(process.pid, start))


if __name__ == "__main__":
    unittest.main()
