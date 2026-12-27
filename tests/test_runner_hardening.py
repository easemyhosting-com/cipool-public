"""SIMULATED: opt-in runner hardening ([runner] read_only_root, tmpfs_size, network). Docker and kubectl are faked."""
import json, os, shlex, sys, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import kubernetes as k8s, machines

IMAGE = "registry.example/runner@sha256:" + "a" * 64
CFG = {"image": IMAGE, "uid": 1001, "gid": 1001, "entrypoint": "/usr/local/bin/cipool-runner"}
WORKER = {"in_cluster": True, "namespace": "cipool-runners", "slots": 1}
# The argv Executor.start built before the hardening options existed. Defaults must keep producing exactly this.
DEFAULT_ARGV = ["docker", "run", "-i", "--rm", "--name", "r1", "--label", "cipool=1", "--label", "cipool.repo=o/r",
                "--user", "1001:1001", "--pids-limit", "1024", "--security-opt", "no-new-privileges",
                "--cap-drop", "ALL", "--log-driver", "none", "--entrypoint", "/usr/local/bin/cipool-runner", IMAGE]
SCRATCH = ("/tmp", "/home/runner/_work", "/home/runner/_diag", "/home/runner/_home", "/home/runner/.cipool")


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, input=None, timeout=60):
        self.calls.append((cmd, input))
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def docker_argv(**cfg):
    rec = Recorder()
    # The lifetime watchdog wraps the launch; these tests check the run arguments, so keep the plain command.
    machines.LocalExecutor({"kind": "local"}, {"worker_lifetime_watchdog": False, **CFG, **cfg}, rec).start("r1", "o/r", "JIT")
    (cmd, stdin), = rec.calls
    assert cmd[:2] == ["sh", "-c"] and stdin == "JIT\n"
    return shlex.split(cmd[2])


def tmpfs_mounts(argv):
    return dict(argv[i + 1].split(":", 1) for i, arg in enumerate(argv) if arg == "--tmpfs")


class Defaults(unittest.TestCase):
    def test_default_docker_argv_is_unchanged(self):
        self.assertEqual(docker_argv(), DEFAULT_ARGV)
        self.assertEqual(docker_argv(read_only_root=False), DEFAULT_ARGV)

    def test_default_pod_has_no_scratch_volumes(self):
        o = k8s.pod_overrides("r1", "o/r", {**k8s.validate_worker("c", WORKER), "machine": "c"}, CFG)
        (container,) = o["spec"]["containers"]
        self.assertNotIn("volumes", o["spec"])
        self.assertNotIn("readOnlyRootFilesystem", container["securityContext"])
        self.assertNotIn("env", container)


class DockerReadOnly(unittest.TestCase):
    def test_read_only_adds_flags_and_a_capped_tmpfs_per_path(self):
        argv = docker_argv(read_only_root=True)
        head, tail = argv[:len(DEFAULT_ARGV) - 3], argv[-3:]
        self.assertEqual(head, DEFAULT_ARGV[:-3], "existing flags keep their order")
        self.assertEqual(tail, DEFAULT_ARGV[-3:], "the entrypoint and image stay last")
        self.assertIn("--read-only", argv)
        self.assertEqual(argv[argv.index("--env") + 1], "HOME=/home/runner/_home")
        mounts = tmpfs_mounts(argv)
        self.assertEqual(tuple(mounts), SCRATCH)
        self.assertEqual(mounts["/tmp"], "rw,exec,nosuid,nodev,size=1g,mode=1777")
        for path in SCRATCH[1:]:
            self.assertEqual(mounts[path], "rw,exec,nosuid,nodev,size=1g,uid=1001,gid=1001,mode=0700")

    def test_disk_uses_fresh_anonymous_volumes_and_removes_them(self):
        cfg = {**CFG, "read_only_root": True, "scratch_medium": "disk"}
        argv = docker_argv(**cfg)
        self.assertIn("--rm", argv)
        self.assertIn("--read-only", argv)
        self.assertIn("HOME=/home/runner/_home", argv)
        self.assertNotIn("--tmpfs", argv)
        self.assertEqual(tuple(argv[i+1] for i, arg in enumerate(argv) if arg == "--volume"), SCRATCH)
        rec = Recorder()
        worker = machines.LocalExecutor({"kind": "local"}, {**cfg, "worker_lifetime_watchdog": True}, rec)
        self.assertEqual(worker.workspace(), "disk")
        worker.start("r1", "o/r", "JIT")
        self.assertIn("docker rm -f -v r1", rec.calls[0][0][-1])
        worker.stop("r1")
        self.assertEqual(rec.calls[-1][0][-1], "docker rm -f -v r1")
        self.assertEqual(docker_argv(read_only_root=True, scratch_medium="memory"), docker_argv(read_only_root=True))

    def test_disk_excludes_podman_before_reserving_a_runner(self):
        from test_cipool import make_engine, add_machine
        engine, db, _, _ = make_engine(live=False)
        self.addCleanup(db.close)
        add_machine(db, "node")
        db.x("UPDATE machines SET container_runtime='podman'")
        self.assertTrue(engine._free_machines())
        engine.cfg["runner"].update(read_only_root=True, scratch_medium="disk")
        self.assertFalse(engine._free_machines())

    def test_disk_is_docker_only(self):
        cfg = {**CFG, "read_only_root": True, "scratch_medium": "disk"}
        rec = Recorder()
        with self.assertRaisesRegex(ValueError, "requires Docker"):
            machines.LocalExecutor({"kind": "local", "container_runtime": "podman"}, cfg, rec).start("r1", "o/r", "JIT")
        self.assertFalse(rec.calls)
        w = {**k8s.validate_worker("c", WORKER), "machine": "c"}
        self.assertEqual(k8s.pod_overrides("r1", "o/r", w, cfg),
                         k8s.pod_overrides("r1", "o/r", w, {**cfg, "scratch_medium": "memory"}))

    def test_tmpfs_size_and_ids_follow_the_config(self):
        mounts = tmpfs_mounts(docker_argv(read_only_root=True, tmpfs_size="512m", uid=2000, gid=3000))
        self.assertIn("size=512m", mounts["/tmp"])
        self.assertIn("size=512m,uid=2000,gid=3000", mounts["/home/runner/_work"])

    def test_ssh_worker_gets_the_same_quoted_command(self):
        rec = Recorder()
        m = {"name": "w", "kind": "ssh", "host": "w.example.test"}
        machines.SSHExecutor(m, {**CFG, "read_only_root": True, "worker_lifetime_watchdog": False},
                             rec).start("r1", "o/r", "JIT")
        (cmd, _), = rec.calls
        self.assertEqual(shlex.split(cmd[-1]), docker_argv(read_only_root=True))


class DockerNetwork(unittest.TestCase):
    def test_network_attaches_runners_to_the_named_network(self):
        argv = docker_argv(network="cipool-egress")
        self.assertEqual(argv, DEFAULT_ARGV[:-3] + ["--network", "cipool-egress"] + DEFAULT_ARGV[-3:])

    def test_none_is_allowed_when_set_explicitly(self):
        self.assertEqual(docker_argv(network="none")[-5:-3], ["--network", "none"])

    def test_empty_network_means_the_default_bridge(self):
        self.assertEqual(docker_argv(network=""), DEFAULT_ARGV)

    def test_options_combine(self):
        argv = docker_argv(network="cipool-egress", read_only_root=True, tmpfs_size="2g")
        self.assertIn("--read-only", argv)
        self.assertEqual(argv[-5:-3], ["--network", "cipool-egress"])
        self.assertTrue(all("size=2g" in v for v in tmpfs_mounts(argv).values()))

    def test_pods_ignore_the_docker_network(self):
        w = {**k8s.validate_worker("c", WORKER), "machine": "c"}
        self.assertEqual(k8s.pod_overrides("r1", "o/r", w, {**CFG, "network": "cipool-egress"}),
                         k8s.pod_overrides("r1", "o/r", w, CFG))


class Validation(unittest.TestCase):
    def bad(self, pattern, **cfg):
        with self.assertRaisesRegex(ValueError, pattern):
            machines.validate_runner_config({**CFG, **cfg})
        with self.assertRaisesRegex(ValueError, pattern):
            docker_argv(**cfg)

    def test_rejects_unknown_keys(self):
        self.bad("may set only", read_only=True)
        self.bad("may set only", privileged=True)

    def test_read_only_root_must_be_a_boolean(self):
        for value in ("true", 1, None, "yes"):
            self.bad("read_only_root must be true or false", read_only_root=value)

    def test_scratch_medium_validation(self):
        for value in ("", None, False, [], "other"):
            self.bad("scratch_medium", read_only_root=True, scratch_medium=value)
        self.bad("needs read_only_root", scratch_medium="disk")

    def test_tmpfs_size_format_range_and_dependency(self):
        for value in ("1", "1G", "0g", "1.5g", "1gb", "-1g", " 1g", 1, "65g", "1023k", "", "1t"):
            self.bad("tmpfs_size must be", read_only_root=True, tmpfs_size=value)
        self.bad("needs read_only_root", tmpfs_size="1g")
        self.bad("needs read_only_root", tmpfs_size="1g", read_only_root=False)
        for value in ("1m", "1024k", "64g", "750m"):
            machines.validate_runner_config({**CFG, "read_only_root": True, "tmpfs_size": value})

    def test_network_name(self):
        for value in ("host", "HOST", "Host"):
            self.bad("must not be host", network=value)
        for value in ("container:abc", "a b", "-net", "net;rm -rf /", "x" * 64, 1, None, "../x", "net$(id)"):
            self.bad("must be a Docker network name", network=value)
        for value in ("none", "bridge", "cipool-egress", "ci_net.1", "x" * 63):
            machines.validate_runner_config({**CFG, "network": value})

    def test_existing_keys_still_pass(self):
        machines.validate_runner_config({**CFG, "memory": "4g", "cpus": "2", "pids_limit": 512})


class KubernetesReadOnly(unittest.TestCase):
    def overrides(self, cfg=None, **worker):
        w = {**k8s.validate_worker("c", {**WORKER, **worker}), "machine": "c"}
        return k8s.pod_overrides("r1", "o/r", w, {**CFG, "read_only_root": True, **(cfg or {})})

    def test_read_only_root_with_memory_emptydirs_at_the_docker_paths(self):
        o = self.overrides()
        spec, (container,) = o["spec"], o["spec"]["containers"]
        self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertIs(container["securityContext"]["allowPrivilegeEscalation"], False)
        volumes = {v["name"]: v["emptyDir"] for v in spec["volumes"]}
        mounts = {m["mountPath"]: m["name"] for m in container["volumeMounts"]}
        self.assertEqual(tuple(mounts), SCRATCH)
        self.assertEqual(set(mounts.values()), set(volumes))
        for empty_dir in volumes.values():
            self.assertEqual(empty_dir, {"medium": "Memory", "sizeLimit": "1Gi"})
        self.assertEqual(container["env"], [{"name": "HOME", "value": "/home/runner/_home"}])

    def test_disk_medium_and_size_conversion(self):
        for size, quantity in (("512m", "512Mi"), ("2g", "2Gi"), ("4096k", "4096Ki")):
            o = self.overrides({"tmpfs_size": size}, scratch_medium="disk")
            for volume in o["spec"]["volumes"]:
                self.assertEqual(volume["emptyDir"], {"sizeLimit": quantity})

    def test_scratch_medium_is_validated(self):
        for value in ("Memory", "tmpfs", "", 1):
            with self.assertRaisesRegex(ValueError, "scratch_medium must be memory or disk"):
                k8s.validate_worker("c", {**WORKER, "scratch_medium": value})

    def test_backend_start_validates_and_sends_no_secret_in_the_spec(self):
        rec = Recorder()
        m = {"name": "c", "kind": "kubernetes", "backend": json.dumps(k8s.validate_worker("c", WORKER))}
        machines.executor_for(m, {**CFG, "read_only_root": True}, rec).start("r1", "o/r", "SECRETJIT")
        (cmd, stdin), = rec.calls
        self.assertEqual(stdin, "SECRETJIT\n")
        self.assertNotIn("SECRETJIT", " ".join(cmd))
        overrides = json.loads(next(a for a in cmd if a.startswith("--overrides="))[len("--overrides="):])
        self.assertIs(overrides["spec"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"], True)
        with self.assertRaisesRegex(ValueError, "tmpfs_size needs"):
            machines.executor_for(m, {**CFG, "tmpfs_size": "1g"}, Recorder()).start("r2", "o/r", "JIT")


if __name__ == "__main__":
    unittest.main()
