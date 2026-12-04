"""SIMULATED: the Linux worker bootstrap run end to end against fake commands and a fake filesystem root.

Every host command (useradd, docker, systemctl, loginctl, setpriv, ...) is a logging stub, and the absolute
paths the script reads (/proc, /sys, /etc, /run/user) are rewritten into a temporary directory. Nothing here
touches the real system, and nothing checks real rootless Docker.
"""
import os, shutil, subprocess, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import bootstrap

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticKeyMaterialForTests0000000000"
UID = "1001"
SH = shutil.which("dash") or "/bin/sh"

# One stub for every host command. State lives in $FAKE: users, groups, contexts, the command log.
STUB = r"""#!/bin/sh
FAKE='__FAKE__' ROOT='__ROOT__'
name=$(basename "$0")
printf '%s' "$name" >> "$FAKE/log"; for a in "$@"; do printf ' %s' "$a" >> "$FAKE/log"; done; echo >> "$FAKE/log"
case "$name" in
  id)
    case "$1" in
      -u) [ $# -eq 1 ] && { echo 0; exit 0; }; [ -f "$FAKE/user" ] && echo __UID__ || exit 1 ;;
      -g) echo __UID__ ;;
      -nG) cat "$FAKE/groups" 2>/dev/null || echo cipool ;;
      *) [ -f "$FAKE/user" ] || exit 1 ;;
    esac ;;
  useradd) touch "$FAKE/user"; mkdir -p "$FAKE/home" ;;
  usermod) case "$1" in -aG) echo "cipool $2" > "$FAKE/groups" ;; esac ;;
  gpasswd) echo cipool > "$FAKE/groups" ;;
  getent)
    case "$1" in
      group) [ -f "$FAKE/docker-group" ] || exit 1 ;;
      passwd) echo "$2:x:__UID__:__UID__::$FAKE/home:/bin/sh" ;;
    esac ;;
  groupadd) touch "$FAKE/docker-group" ;;
  loginctl) mkdir -p "$ROOT/run/user/__UID__" && touch "$ROOT/run/user/__UID__/bus" ;;
  setpriv) while case "$1" in --*) true ;; *) false ;; esac; do shift; done; exec "$@" ;;
  dockerd-rootless-setuptool.sh) mkdir -p "$HOME/.config/systemd/user"; touch "$HOME/.config/systemd/user/docker.service" ;;
  systemctl) case "$*" in *"--now docker.service"*) touch "$XDG_RUNTIME_DIR/docker.sock" ;; esac ;;
  docker)
    case "$*" in
      *"ps -q"*) [ -f "$FAKE/ps-fails" ] && { echo 'Cannot connect to the Docker daemon' >&2; exit 1; }
        cat "$FAKE/system-containers" 2>/dev/null || true ;;
      "context inspect"*) [ -f "$FAKE/context-$3" ] || exit 1 ;;
      "context create"*) touch "$FAKE/context-$3" ;;
      "info --format"*) echo '["name=seccomp","name=rootless","name=cgroupns"]' ;;
    esac ;;
  uname) echo 6.8.0-synthetic ;;
esac
exit 0
"""
STUBS = ("id useradd usermod gpasswd getent groupadd loginctl setpriv su ssh-keygen docker systemctl uname sleep "
         "newuidmap newgidmap dockerd-rootless-setuptool.sh rootlesskit slirp4netns").split()
REAL = ("sh dash cat awk grep tr cut mv mkdir chmod touch printf rm env basename").split()
PATHS = ("/proc/sys/", "/sys/fs/cgroup/", "/etc/subuid", "/etc/subgid", "/etc/apparmor.d", "/etc/systemd/system",
         "/run/user/", "/etc/ssh/ssh_host_")


class Host:
    """A fake Linux host. Defaults satisfy every rootless precondition; tests take pieces away."""

    def __init__(self, tmp):
        self.root, self.fake, self.bin = (os.path.join(tmp, d) for d in ("root", "fake", "bin"))
        for d in (self.root, self.fake, self.bin):
            os.makedirs(d)
        stub = os.path.join(self.bin, "_stub")
        with open(stub, "w") as f:
            f.write(STUB.replace("__UID__", UID).replace("__FAKE__", self.fake).replace("__ROOT__", self.root))
        os.chmod(stub, 0o755)
        for name in STUBS:
            os.symlink(stub, os.path.join(self.bin, name))
        for name in REAL:
            if not os.path.exists(os.path.join(self.bin, name)) and shutil.which(name):
                os.symlink(shutil.which(name), os.path.join(self.bin, name))
        self.write("sys/fs/cgroup/cgroup.controllers", "cpu memory pids\n")
        self.write("proc/sys/user/max_user_namespaces", "63000\n")
        self.write("etc/subuid", "someone-else:100000:65536\ncipool:165536:65536\n")
        self.write("etc/subgid", "someone-else:100000:65536\ncipool:165536:65536\n")
        os.makedirs(os.path.join(self.root, "etc/apparmor.d"))

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def remove_command(self, name):
        os.unlink(os.path.join(self.bin, name))

    def state(self, name, text=""):
        if name == "user":
            os.makedirs(os.path.join(self.fake, "home"), exist_ok=True)
        with open(os.path.join(self.fake, name), "w") as f:
            f.write(text)

    def run(self, rootless=None):
        script = bootstrap.render("linux", KEY, "")
        for p in PATHS:
            script = script.replace(p, self.root + p)
        env = {"PATH": self.bin, "FAKE": self.fake, "ROOT": self.root}
        if rootless is not None:
            env["CIPOOL_ROOTLESS"] = rootless
        open(os.path.join(self.fake, "log"), "w").close()
        r = subprocess.run([SH, "-s"], input=script, capture_output=True, text=True, env=env, timeout=30)
        with open(os.path.join(self.fake, "log")) as f:
            r.log = [line for line in f.read().splitlines() if not line.startswith(("ssh-keygen", "sleep"))]
        return r


# The default path's host commands, as the script ran them before rootless mode existed.
DEFAULT_LOG = [
    "id -u", "id cipool", "useradd --system --create-home --shell /bin/sh cipool", "usermod -p * cipool",
    "getent group docker", "groupadd docker", "usermod -aG docker cipool", "loginctl enable-linger cipool",
    "getent passwd cipool", "id -g cipool", f"setpriv --reuid=cipool --regid={UID} --init-groups env HOME_DIR=@HOME "
    "OPTS=restrict PUBKEY=" + KEY + " /bin/sh -s",
    "su -s /bin/sh cipool -c docker info --format \"{{.ServerVersion}}\"",
]


class DefaultPathUnchanged(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = Host(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def expected(self):
        return [line.replace("@HOME", os.path.join(self.host.fake, "home")) for line in DEFAULT_LOG]

    def test_unset_and_zero_run_the_same_commands_as_before(self):
        for value in (None, "0"):
            with self.subTest(CIPOOL_ROOTLESS=value):
                for f in ("user", "groups", "docker-group"):
                    if os.path.exists(os.path.join(self.host.fake, f)):
                        os.unlink(os.path.join(self.host.fake, f))
                r = self.host.run(value)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.log, self.expected())
                self.assertIn("the docker group is root-equivalent", r.stdout)
                self.assertNotIn("ootless", r.stdout + r.stderr)
        with open(os.path.join(self.host.fake, "home/.ssh/authorized_keys")) as f:
            self.assertEqual(f.read(), f"restrict {KEY} cipool-controller\n")

    def test_default_path_ignores_rootless_preconditions(self):
        os.unlink(os.path.join(self.host.root, "etc/subuid"))
        os.unlink(os.path.join(self.host.root, "sys/fs/cgroup/cgroup.controllers"))
        self.host.remove_command("newuidmap")
        r = self.host.run()
        self.assertEqual((r.returncode, r.log), (0, self.expected()), r.stderr)

    def test_unknown_value_fails_before_any_change(self):
        r = self.host.run("yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("CIPOOL_ROOTLESS must be 0 or 1", r.stderr)
        self.assertEqual(r.log, ["id -u"])


class RootlessPreconditions(unittest.TestCase):
    """Each missing precondition stops the script with a clear message before it creates or changes anything."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = Host(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def assert_refused(self, message):
        r = self.host.run("1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(message, r.stderr)
        self.assertIn("Nothing was changed", r.stderr)
        changes = [c for c in r.log if c.split()[0] in
                   ("useradd", "usermod", "gpasswd", "groupadd", "loginctl", "setpriv", "systemctl")]
        self.assertEqual(changes, [])
        self.assertFalse(os.path.exists(os.path.join(self.host.root, "etc/systemd/system")))
        return r

    def test_missing_commands(self):
        for name, message in (("newuidmap", "uidmap package"), ("newgidmap", "uidmap package"),
                              ("dockerd-rootless-setuptool.sh", "docker-ce-rootless-extras"),
                              ("rootlesskit", "docker-ce-rootless-extras"), ("systemctl", "needs systemd"),
                              ("loginctl", "needs systemd"), ("slirp4netns", "network driver")):
            with self.subTest(name):
                self.host.remove_command(name)
                self.assert_refused(message)
                os.symlink(os.path.join(self.host.bin, "_stub"), os.path.join(self.host.bin, name))

    def test_pasta_is_an_accepted_network_driver(self):
        self.host.remove_command("slirp4netns")
        os.symlink(os.path.join(self.host.bin, "_stub"), os.path.join(self.host.bin, "pasta"))
        self.assertEqual(self.host.run("1").returncode, 0)

    def test_cgroup_v1(self):
        os.unlink(os.path.join(self.host.root, "sys/fs/cgroup/cgroup.controllers"))
        self.assert_refused("cgroup v2")

    def test_user_namespaces_off(self):
        self.host.write("proc/sys/kernel/unprivileged_userns_clone", "0\n")
        self.assert_refused("unprivileged user namespaces are off")
        self.host.write("proc/sys/kernel/unprivileged_userns_clone", "1\n")
        self.host.write("proc/sys/user/max_user_namespaces", "0\n")
        self.assert_refused("max_user_namespaces is 0")

    def test_apparmor_restriction_needs_a_rootlesskit_profile(self):
        self.host.write("proc/sys/kernel/apparmor_restrict_unprivileged_userns", "1\n")
        self.assert_refused("AppArmor")
        self.host.write("etc/apparmor.d/home.user.bin.rootlesskit", "profile rootlesskit /usr/bin/rootlesskit {}\n")
        self.assertEqual(self.host.run("1").returncode, 0)

    def test_subordinate_ids(self):
        self.host.write("etc/subuid", "someone-else:100000:65536\n")
        r = self.assert_refused("no range of 65536 IDs in")
        self.assertIn("cipool:231072:65536", r.stderr, "suggests a range past every line in both files")
        self.host.write("etc/subuid", "cipool:165536:65536\n")
        self.host.write("etc/subgid", "cipool:165536:1000\n")
        self.assert_refused("subgid")

    def test_subordinate_ids_by_uid_for_an_existing_user(self):
        self.host.state("user")
        self.host.write("etc/subuid", f"{UID}:165536:65536\n")
        self.host.write("etc/subgid", f"{UID}:165536:65536\n")
        self.assertEqual(self.host.run("1").returncode, 0)

    def test_runners_still_on_the_system_daemon(self):
        self.host.state("system-containers", "0123456789ab\n")
        self.assert_refused("Drain this worker first")

    def test_system_daemon_query_failure_refuses_instead_of_passing(self):
        self.host.state("ps-fails")
        self.assert_refused("cannot query the system Docker daemon")

    def test_setpriv_missing_refuses_before_any_change(self):
        self.host.remove_command("setpriv")
        self.assert_refused("setpriv not found")


class RootlessInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = Host(self.tmp.name)
        self.sock = f"unix://{self.host.root}/run/user/{UID}/docker.sock"

    def tearDown(self):
        self.tmp.cleanup()

    def test_installs_for_the_worker_and_records_the_socket_in_its_docker_context(self):
        r = self.host.run("1")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = r.log
        self.assertFalse([c for c in log if "docker" in c.split()[:3] and c.startswith(("usermod", "groupadd"))])
        self.assertNotIn("getent group docker", log)
        dropin = os.path.join(self.host.root, f"etc/systemd/system/user@{UID}.service.d/cipool-delegate.conf")
        with open(dropin) as f:
            self.assertEqual(f.read(), "[Service]\nDelegate=cpu cpuset io memory pids\n")
        order = ["systemctl daemon-reload", f"systemctl try-restart user@{UID}.service", "loginctl enable-linger cipool",
                 "dockerd-rootless-setuptool.sh install", "systemctl --user enable --now docker.service",
                 "docker context inspect cipool-rootless",
                 f"docker context create cipool-rootless --description cipool rootless Docker --docker host={self.sock}",
                 "docker context use cipool-rootless"]
        self.assertEqual([c for c in log if c in order], order)
        self.assertEqual(log.count("loginctl enable-linger cipool"), 1, "lingering is not duplicated")
        self.assertIn(f"OK: rootless Docker for cipool at {self.sock}", r.stdout)
        self.assertIn("is not in the docker group", r.stdout)
        self.assertNotIn("root-equivalent", r.stdout)

    def test_second_run_is_safe(self):
        self.assertEqual(self.host.run("1").returncode, 0)
        r = self.host.run("1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("dockerd-rootless-setuptool.sh install", r.log)
        self.assertNotIn("systemctl daemon-reload", r.log, "an unchanged drop-in does not restart the user manager")
        self.assertIn(f"docker context update cipool-rootless --docker host={self.sock}", r.log)
        self.assertFalse([c for c in r.log if c.startswith(("docker context create", "useradd"))])
        with open(os.path.join(self.host.fake, "home/.ssh/authorized_keys")) as f:
            self.assertEqual(f.read().count("cipool-controller"), 1)

    def test_converting_a_docker_group_worker_removes_the_group(self):
        self.host.state("user")
        self.host.state("groups", "cipool docker\n")
        r = self.host.run("1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gpasswd -d cipool docker", r.log)
        self.assertIn("removed cipool from the docker group", r.stdout)

    def test_fails_when_the_user_manager_never_starts(self):
        loginctl = os.path.join(self.host.bin, "loginctl")
        os.unlink(loginctl)
        with open(loginctl, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(loginctl, 0o755)
        r = self.host.run("1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("user manager is not running", r.stderr)
        self.assertFalse([c for c in r.log if c.startswith("dockerd-rootless-setuptool.sh")])


class Text(unittest.TestCase):
    def test_rendered_script_parses_in_both_shells(self):
        script = bootstrap.render("linux", KEY, bootstrap.TAILNET_RANGES)
        for shell in ("sh", "bash", "dash"):
            if shutil.which(shell):
                r = subprocess.run([shell, "-n"], input=script, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_rootless_work_in_the_home_runs_as_the_worker(self):
        script = bootstrap.render("linux", KEY)
        head, _, rest = script.partition("<<'ROOTLESS_WORKER'")
        body = rest.split("\nROOTLESS_WORKER\n", 1)[0]
        self.assertIn("dockerd-rootless-setuptool.sh install", body)
        self.assertIn("docker context use cipool-rootless", body)
        self.assertNotIn("dockerd-rootless-setuptool.sh install", head)
        self.assertIn("env -i HOME=", head.rsplit("setpriv", 1)[1])


if __name__ == "__main__":
    unittest.main()
