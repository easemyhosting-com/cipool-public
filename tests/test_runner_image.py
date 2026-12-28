"""Runner image entrypoint (runner/cipool-runner) and its build files. No Docker needed.

The wrapper is run with `sh` against a stub runner listener (CIPOOL_RUNNER_HOME), so these tests are simulated: they
check the wrapper's input rules and how it hands the config over, not the real runner. runner/test/smoke.sh runs the
same rules against the built image.
"""
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest

from cipool import measure
from cipool.machines import validate_runner_config

ROOT = os.path.join(os.path.dirname(__file__), "..")
WRAPPER = os.path.join(ROOT, "runner", "cipool-runner")
FAKE_JIT = "Q0lQT09MLUZBS0UtSklULUNPTkZJRw=="  # base64 of a marker string, not a credential

STUB = """#!/bin/sh
out=$CIPOOL_TEST_OUT
printf '%s' "${ACTIONS_RUNNER_INPUT_JITCONFIG-<unset>}" > "$out/env"
printf '%s\\n' "$@" > "$out/argv"
cat > "$out/stdin"
pwd > "$out/cwd"
env | grep -c '^line=' > "$out/line_vars" || true
"""


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as file:
        return file.read()


def coreutils_env():
    """An `env` with --default-signal, which the runner image has. macOS has it only as Homebrew's genv."""
    for name in ("env", "genv"):
        path = shutil.which(name)
        if path and subprocess.run([path, "--default-signal=INT", "true"], capture_output=True).returncode == 0:
            return path
    return None


ENV = coreutils_env()


@unittest.skipUnless(shutil.which("timeout") and ENV,
                     "needs timeout and env --default-signal from GNU coreutils 8.31+, as in the runner image")
class Wrapper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.out = os.path.join(self.tmp.name, "out")
        os.makedirs(os.path.join(self.home, "bin"))
        os.makedirs(self.out)
        self.tools = os.path.join(self.tmp.name, "tools")
        os.makedirs(self.tools)
        os.symlink(ENV, os.path.join(self.tools, "env"))
        self.listener = os.path.join(self.home, "bin", "Runner.Listener")
        with open(self.listener, "w", encoding="utf-8") as file:
            file.write(STUB)
        os.chmod(self.listener, 0o755)

    def env(self, path=None, **extra):
        return {"PATH": self.tools + os.pathsep + (path or os.environ.get("PATH", "/usr/bin:/bin")),
                "CIPOOL_RUNNER_HOME": self.home, "CIPOOL_TEST_OUT": self.out, **extra}

    def run_wrapper(self, data, path=None, **extra):
        env = self.env(path, **extra)
        return subprocess.run(["sh", WRAPPER], input=data, capture_output=True, env=env, timeout=20)

    def output(self, name):
        with open(os.path.join(self.out, name), encoding="utf-8") as file:
            return file.read()

    def assert_rejected(self, data, message):
        for name in os.listdir(self.out):
            os.remove(os.path.join(self.out, name))
        result = self.run_wrapper(data)
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn(message, result.stderr.decode())
        self.assertFalse(os.path.exists(os.path.join(self.out, "env")), "the listener must not start")
        self.assertNotIn(FAKE_JIT.encode(), result.stderr + result.stdout, "errors must not echo the input")

    def test_hands_the_config_over_in_the_environment_only(self):
        result = self.run_wrapper(FAKE_JIT.encode() + b"\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output("env"), FAKE_JIT)
        self.assertEqual(self.output("argv"), "run\n", "the config must never be an argument")
        self.assertEqual(self.output("stdin"), "", "the listener gets no stdin")
        self.assertEqual(os.path.realpath(self.output("cwd").strip()), os.path.realpath(self.home))
        self.assertEqual(self.output("line_vars").strip(), "0")
        self.assertNotIn(FAKE_JIT.encode(), result.stdout + result.stderr)

    def test_accepts_a_final_line_without_newline(self):
        result = self.run_wrapper(FAKE_JIT.encode())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output("env"), FAKE_JIT)

    def test_reads_only_the_first_line(self):
        result = self.run_wrapper(FAKE_JIT.encode() + b"\nsecond-line\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output("env"), FAKE_JIT)
        self.assertEqual(self.output("stdin"), "")

    def test_rejects_missing_or_empty_input(self):
        self.assert_rejected(b"", "no JIT config on stdin")
        self.assert_rejected(b"\n", "empty JIT config on stdin")

    def test_exits_when_no_complete_line_arrives_in_time(self):
        # stdin stays open, as it does for a pod whose controller stopped before it sent the config.
        for sent in (b"", FAKE_JIT.encode()):
            with self.subTest(sent=len(sent)):
                process = subprocess.Popen(["sh", WRAPPER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, env=self.env(CIPOOL_JIT_WAIT_S="1"))
                self.addCleanup(process.kill)
                process.stdin.write(sent)
                process.stdin.flush()
                self.assertEqual(process.wait(timeout=15), 64)
                output = process.stdout.read() + process.stderr.read()
                for stream in (process.stdin, process.stdout, process.stderr):
                    stream.close()
                self.assertIn(b"within 1 seconds", output)
                self.assertNotIn(FAKE_JIT.encode(), output)
                self.assertFalse(os.path.exists(os.path.join(self.out, "env")), "the listener must not start")

    def test_the_wait_limit_does_not_apply_once_the_config_arrived(self):
        with open(self.listener, "w", encoding="utf-8") as file:
            file.write(STUB + "sleep 2\necho finished > \"$out/finished\"\n")
        result = self.run_wrapper(FAKE_JIT.encode() + b"\n", CIPOOL_JIT_WAIT_S="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output("finished"), "finished\n")

    def test_rejects_a_wait_limit_that_would_never_end(self):
        for value in ("0", "00", "-1", "1m", "inf", " 5"):
            with self.subTest(value=value):
                result = self.run_wrapper(FAKE_JIT.encode() + b"\n", CIPOOL_JIT_WAIT_S=value)
                self.assertEqual(result.returncode, 64)
                self.assertIn(b"CIPOOL_JIT_WAIT_S", result.stderr)

    def test_rejects_whitespace_and_more_than_one_token(self):
        for data in (b"   \n", b"\t\n", FAKE_JIT.encode() + b" extra\n", b" " + FAKE_JIT.encode() + b"\n",
                     FAKE_JIT.encode() + b"\r\n", FAKE_JIT.encode() + b"\t\n"):
            with self.subTest(data=data[:8]):
                self.assert_rejected(data, "not a single base64 token")

    def test_rejects_characters_outside_base64(self):
        for data in (b"abc;rm\n", b"abc$(id)\n", b"abc\x1bdef\n", "abcé\n".encode()):
            with self.subTest(data=data):
                self.assert_rejected(data, "not a single base64 token")

    def test_rejects_oversized_input(self):
        self.assert_rejected(b"A" * 65537 + b"\n", "larger than 65536 bytes")
        result = self.run_wrapper(b"A" * 65536 + b"\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refuses_to_run_as_root(self):
        fake_bin = os.path.join(self.tmp.name, "fakebin")
        os.makedirs(fake_bin)
        fake_id = os.path.join(fake_bin, "id")
        with open(fake_id, "w", encoding="utf-8") as file:
            file.write("#!/bin/sh\necho 0\n")
        os.chmod(fake_id, 0o755)
        result = self.run_wrapper(FAKE_JIT.encode() + b"\n", path=fake_bin + os.pathsep + os.environ["PATH"])
        self.assertEqual(result.returncode, 64)
        self.assertIn("refusing to run as root", result.stderr.decode())
        self.assertFalse(os.path.exists(os.path.join(self.out, "env")))

    def test_fails_closed_without_a_listener(self):
        os.remove(self.listener)
        self.assert_rejected(FAKE_JIT.encode() + b"\n", "runner listener not found")

    def test_creates_the_state_files_the_image_symlinks_to(self):
        result = self.run_wrapper(FAKE_JIT.encode() + b"\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = os.path.join(self.home, ".cipool")
        expected = {".runner": "{}", ".credentials": "{}", ".credentials_rsaparams": ""}
        for name, content in expected.items():
            path = os.path.join(state, name)
            with open(path, encoding="utf-8") as file:
                self.assertEqual(file.read(), content)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, name)
            with open(path, encoding="utf-8") as file:
                self.assertNotIn(FAKE_JIT, file.read(), "the wrapper never writes the input")

    def test_fails_closed_when_the_state_directory_is_not_writable(self):
        state = os.path.join(self.home, ".cipool")
        os.makedirs(state)
        os.chmod(state, 0o500)
        self.addCleanup(os.chmod, state, 0o700)
        if os.access(state, os.W_OK):
            self.skipTest("running as a user that ignores directory permissions")
        self.assert_rejected(FAKE_JIT.encode() + b"\n", "is not writable")

    def cgroup(self, **files):
        path = tempfile.mkdtemp(dir=self.tmp.name)
        for name, content in {"cgroup.type": "domain\n", **files}.items():
            with open(os.path.join(path, name.replace("_", ".", 1)), "w", encoding="utf-8") as file:
                file.write(content)
        return path

    COUNTERS = {"memory_peak": "3006477107\n", "memory_max": "3221225472\n",
                "memory_stat": "anon 10\nshmem 1932735283\nshmem_thp 5\n",
                "memory_events": "low 0\nhigh 4\nmax 17\noom 3\noom_kill 2\noom_group_kill 0\n",
                "cpu_stat": "usage_usec 155000000\nuser_usec 1\nthrottled_usec 289000000\n",
                "cpu_max": "150000 100000\n",
                "memory_pressure": "some avg10=0.00 avg60=1.50 avg300=0.20 total=42000000\n"
                                   "full avg10=0.00 avg60=0.50 avg300=0.10 total=9000000\n",
                "memory_swap.peak": "1048576\n"}

    def usage(self, listener="", **files):
        with open(self.listener, "w", encoding="utf-8") as file:
            file.write(STUB + listener)
        return self.run_wrapper(FAKE_JIT.encode() + b"\n", CIPOOL_CGROUP_DIR=self.cgroup(**files))

    def test_reports_the_counters_after_the_listener_ends_and_keeps_its_status(self):
        result = self.usage("echo listener-output; exit 7\n", **self.COUNTERS)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"cipool-usage v=1 memory_peak=3006477107 memory_limit=3221225472 "
                         b"memory_shmem=1932735283 oom_kills=2 cpu_usec=155000000 throttled_usec=289000000 "
                         b"cpu_limit_milli=1500 memory_stall_usec=42000000 memory_limit_hits=17 swap_peak=1048576\n",
                         "stdout holds only the report")
        self.assertIn(b"listener-output", result.stderr)
        self.assertEqual(measure.parse(result.stdout)["memory_peak"], 3006477107)

    def test_leaves_out_what_it_cannot_read_and_reports_no_limit_as_zero(self):
        result = self.usage(memory_max="max\n", cpu_max="max 100000\n", memory_peak="", cpu_stat="usage_usec x\n")
        self.assertEqual((result.returncode, result.stdout),
                         (0, b"cipool-usage v=1 memory_limit=0 cpu_limit_milli=0\n"))

    def test_leaves_out_pressure_it_does_not_understand(self):
        for pressure in ("", "full avg10=0.00 avg60=0.00 avg300=0.00 total=5\n", "some total=5\n",
                         "some avg10=0.00 avg60=0.00 avg300=0.00 total=\n"):
            with self.subTest(pressure=pressure):
                result = self.usage(memory_pressure=pressure)
                self.assertEqual((result.returncode, result.stdout), (0, b"cipool-usage v=1\n"))

    def test_reports_nothing_without_a_container_cgroup(self):
        path = self.cgroup(**self.COUNTERS)
        os.remove(os.path.join(path, "cgroup.type"))
        result = self.run_wrapper(FAKE_JIT.encode() + b"\n", CIPOOL_CGROUP_DIR=path)
        self.assertEqual((result.returncode, result.stdout), (0, b""))

    @staticmethod
    def end(process):
        """End the wrapper's whole process group, the stub listener included, then reap it and close its pipes."""
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # already gone (macOS refuses a group that holds only an exited process)
        process.wait(timeout=10)
        for stream in (process.stdin, process.stdout):
            stream.close()

    def test_the_listener_can_be_interrupted(self):
        """Job processes inherit the listener's signal settings, and GitHub cancels a step with SIGINT first."""
        with open(self.listener, "w", encoding="utf-8") as file:
            file.write(STUB + "trap 'echo int > \"$out/signal\"' INT\nkill -INT $$\n")
        result = self.run_wrapper(FAKE_JIT.encode() + b"\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output("signal"), "int\n")

    def test_passes_a_stop_signal_on_and_still_reports(self):
        with open(self.listener, "w", encoding="utf-8") as file:
            file.write(STUB + "trap 'echo stopped > \"$out/stopped\"; exit 5' TERM\n"
                              "touch \"$out/ready\"\nwhile :; do sleep 0.1; done\n")
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum):
                for name in ("ready", "stopped"):
                    if os.path.exists(os.path.join(self.out, name)):
                        os.remove(os.path.join(self.out, name))
                process = subprocess.Popen(["sh", WRAPPER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL,
                                           env=self.env(CIPOOL_CGROUP_DIR=self.cgroup(**self.COUNTERS)),
                                           # sh cannot trap a signal it inherits as ignored, as background jobs do.
                                           preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                                           start_new_session=True)
                self.addCleanup(self.end, process)
                process.stdin.write(FAKE_JIT.encode() + b"\n")
                process.stdin.flush()
                deadline = time.monotonic() + 10
                while not os.path.exists(os.path.join(self.out, "ready")) and time.monotonic() < deadline:
                    time.sleep(0.05)
                process.send_signal(signum)
                stdout, _ = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 5, "the listener's own status")
                self.assertEqual(self.output("stopped"), "stopped\n")
                self.assertTrue(measure.parse(stdout))

    def test_never_puts_the_config_in_argv_or_uses_sudo(self):
        script = read("runner", "cipool-runner")
        code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("sudo", code)
        self.assertNotIn("--jitconfig", code)
        self.assertIn('exec env --default-signal=INT,QUIT "$listener" run </dev/null', code)
        self.assertTrue(os.stat(WRAPPER).st_mode & stat.S_IXUSR, "the wrapper must be executable in Git")


class BuildFiles(unittest.TestCase):
    def test_base_image_is_pinned_by_version_and_digest(self):
        dockerfile = read("runner", "Dockerfile")
        self.assertRegex(dockerfile, r"(?m)^ARG RUNNER_VERSION=\d+\.\d+\.\d+$")
        self.assertRegex(dockerfile, r"(?m)^ARG RUNNER_BASE_DIGEST=sha256:[0-9a-f]{64}$")
        self.assertIn("FROM ghcr.io/actions/actions-runner:${RUNNER_VERSION}@${RUNNER_BASE_DIGEST} AS runtime",
                      dockerfile)
        self.assertIn("USER 1001:1001", dockerfile)
        self.assertTrue(dockerfile.rstrip().endswith("FROM runtime AS release"),
                        "the published image must be the default (last) target, never the smoke stage")

    def test_jit_files_are_symlinks_into_the_state_mount_point(self):
        dockerfile = read("runner", "Dockerfile")
        self.assertIn("mkdir .cipool _work _diag _home", dockerfile)
        self.assertIn('for f in .runner .credentials .credentials_rsaparams; do ln -s ".cipool/$f" "$f"; done',
                      dockerfile)
        runtime = dockerfile.split("AS runtime", 1)[1].split("AS smoke", 1)[0]
        self.assertLess(runtime.index("USER root"), runtime.index("USER 1001:1001"),
                        "the image must end the runtime stage as the runner user")

    def test_documented_runner_config_passes_live_validation(self):
        validate_runner_config({"image": "ghcr.io/owner/cipool-runner@sha256:" + "0" * 64,
                                "entrypoint": "/usr/local/bin/cipool-runner", "uid": 1001, "gid": 1001})

    def test_workflow_pins_actions_and_limits_permissions(self):
        workflow = read(".github", "workflows", "runner-image.yml")
        uses = re.findall(r"uses:\s*(\S+)", workflow)
        self.assertTrue(uses)
        for ref in uses:
            self.assertRegex(ref, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", f"{ref} is not pinned to a commit")
        self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read\n")
        self.assertEqual(workflow.count("packages: write"), 1)
        self.assertIn("REPOSITORY: ${{ github.repository }}", workflow)
        self.assertIn('image="ghcr.io/$(printf \'%s\' "$REPOSITORY" | tr \'[:upper:]\' \'[:lower:]\')-runner"', workflow)
        self.assertIn("org.opencontainers.image.source=${{ github.server_url }}/${{ github.repository }}", workflow)
        self.assertNotRegex(workflow, r"ghcr\.io/(?!\$\(printf '%s' \"\$REPOSITORY\"|actions/|<repository owner>/)",
                            "push only to the source repository's own runner package")
        self.assertIn("runner/test/smoke.sh", workflow)


if __name__ == "__main__":
    unittest.main()
