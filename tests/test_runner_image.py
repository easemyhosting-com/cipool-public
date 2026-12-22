"""Runner image entrypoint (runner/cipool-runner) and its build files. No Docker needed.

The wrapper is run with `sh` against a stub runner listener (CIPOOL_RUNNER_HOME), so these tests are simulated: they
check the wrapper's input rules and how it hands the config over, not the real runner. runner/test/smoke.sh runs the
same rules against the built image.
"""
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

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


@unittest.skipUnless(shutil.which("timeout"), "needs coreutils timeout, which the runner image has and macOS does not")
class Wrapper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.out = os.path.join(self.tmp.name, "out")
        os.makedirs(os.path.join(self.home, "bin"))
        os.makedirs(self.out)
        self.listener = os.path.join(self.home, "bin", "Runner.Listener")
        with open(self.listener, "w", encoding="utf-8") as file:
            file.write(STUB)
        os.chmod(self.listener, 0o755)

    def env(self, path=None, **extra):
        return {"PATH": path or os.environ.get("PATH", "/usr/bin:/bin"),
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

    def test_never_puts_the_config_in_argv_or_uses_sudo(self):
        script = read("runner", "cipool-runner")
        code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("sudo", code)
        self.assertNotIn("--jitconfig", code)
        self.assertIn('exec "$listener" run </dev/null', code)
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
