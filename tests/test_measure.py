"""What finished runners report about their CPU and memory use: parsing, reading a client's stdout, and storing it.

Simulated: local shell processes and fake workers stand in for Docker, SSH and Kubernetes."""
import json
import sqlite3
import subprocess
import threading
import time
import unittest
from unittest import mock

from cipool import kubernetes, machines, measure
from test_engine_paths import NOW, add_machine, add_repo, make_engine, queue_job

LINE = (b"cipool-usage v=1 memory_peak=3006477107 memory_limit=3221225472 memory_shmem=1932735283 oom_kills=0 "
        b"cpu_usec=155000000 throttled_usec=289000000 cpu_limit_milli=1500 memory_stall_usec=42000000 "
        b"memory_limit_hits=17 swap_peak=1048576")
FIGURES = {"memory_peak": 3006477107, "memory_limit": 3221225472, "memory_shmem": 1932735283, "oom_kills": 0,
           "cpu_usec": 155000000, "throttled_usec": 289000000, "cpu_limit_milli": 1500, "memory_stall_usec": 42000000,
           "memory_limit_hits": 17, "swap_peak": 1048576}


class Parse(unittest.TestCase):
    def test_reads_the_last_line_of_the_output(self):
        self.assertEqual(measure.parse(LINE + b"\n"), FIGURES)
        self.assertEqual(measure.parse(b"cipool-usage v=1 memory_peak=1\nnoise \xff\n" + LINE + b"\r\n"), FIGURES)

    def test_missing_figures_stay_missing(self):
        self.assertEqual(measure.parse(b"cipool-usage v=1 cpu_usec=0 later_field=4\n"), {"cpu_usec": 0})

    def test_refuses_anything_else(self):
        for output in (b"", b"\n", b"cipool-usage v=1\n", b"cipool-usage v=2 cpu_usec=1\n", b"x" + LINE,
                       b"cipool-usage v=1 cpu_usec=-1\n", b"cipool-usage v=1 cpu_usec=1.5\n",
                       b"cipool-usage v=1 cpu_usec=1234567890123456\n", b"cipool-usage v=1 cpu_usec=1 cpu_usec=2\n",
                       b"cipool-usage v=1 cpu_usec=1; DROP TABLE runners\n", b"cipool-usage v=1 cpu_usec=\xd9\xa1\n",
                       b"cipool-usage v=1" + b" cpu_usec=1" * 17):
            with self.subTest(output=output[:50]):
                self.assertEqual(measure.parse(output), {})


class ReadOutput(unittest.TestCase):
    """Real local processes behind the launch gate."""

    def launch(self, script, **kwargs):
        got, done = [], threading.Event()

        def on_output(tail):
            got.append(tail)
            done.set()
        machines.attached_launch(machines._run, ["sh", "-c", script], "JIT\n", on_output=on_output, **kwargs)
        self.assertTrue(done.wait(15), "the output must be delivered")
        return got

    def test_delivers_the_end_of_stdout_and_never_blocks_the_client(self):
        # Far more than a pipe holds: the client could not finish if reading stopped.
        got = self.launch("cat >/dev/null; head -c 1000000 /dev/zero; echo; echo last; echo hidden >&2", name="r-out")
        self.assertEqual(len(got), 1)
        self.assertEqual(len(got[0]), machines.OUTPUT_TAIL_BYTES)
        self.assertTrue(got[0].endswith(b"\nlast\n"), "stderr is not read")

    def test_a_process_that_keeps_stdout_open_does_not_hold_the_launch_or_the_reader(self):
        exits = []
        with mock.patch.object(machines, "OUTPUT_DRAIN_S", 0.3):
            started = time.monotonic()
            got = self.launch("cat >/dev/null; echo early; sleep 20 2>/dev/null & sleep 0.5", name="r-held",
                              on_exit=lambda **_: exits.append(1))
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((got, exits), ([b"early\n"], [1]))
        self.assertFalse(machines.launch_pending("r-held"))

    def test_nothing_starts_when_the_reader_cannot(self):
        real = threading.Thread

        def refuse(*args, target=None, **kwargs):
            if target is machines._read_tail:
                raise RuntimeError("can't start new thread")
            return real(*args, target=target, **kwargs)
        opened, popen = [], subprocess.Popen

        def tracked(*args, **kwargs):
            process = popen(*args, **kwargs)
            self.addCleanup(process.stdout.close)
            self.addCleanup(process.stdin.close)
            return process
        with mock.patch.object(machines.threading, "Thread", refuse), \
                mock.patch.object(machines.subprocess, "Popen", tracked), self.assertRaises(RuntimeError):
            machines.attached_launch(machines._run, ["true"], "JIT\n", name="r-none", on_output=print,
                                     on_spawn=lambda gate: opened.append(1))
        self.assertEqual(opened, [])


class Store(unittest.TestCase):
    """The engine with a fake worker that hands back a runner's output."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=1)
        self.e._sync_inventory = lambda: None
        queue_job(self.g, "alice/app", 1)
        self.outputs = []

        def start(_backend, name, _repo, _jit, on_output=None, **_):
            self.sh.containers.add(name)
            self.outputs.append((name, on_output))
        patch = mock.patch.object(machines.Executor, "start", start)
        patch.start()
        self.addCleanup(patch.stop)
        self.e.tick()
        self.name, self.report = self.outputs[0]

    def rows(self):
        return self.db.q("SELECT * FROM runner_measurements")

    def test_stores_the_figures_with_the_worker_that_ran_the_job(self):
        self.report(LINE + b"\n")
        self.assertEqual(self.rows(), [], "only the tick writes to the database")
        self.e.tick()
        self.assertEqual(self.rows(), [{"runner": self.name, "repo": "alice/app", "machine": "m1", "arch": "x64",
                                        "workspace": "disk", "ended_at": NOW, **FIGURES}])

    def test_a_runner_that_reports_nothing_has_no_row_and_a_missing_figure_is_null(self):
        self.report(b"")
        self.e.tick()
        self.assertEqual(self.rows(), [])
        self.report(b"cipool-usage v=1 cpu_usec=5\n")
        self.e.tick()
        self.assertEqual((self.rows()[0]["cpu_usec"], self.rows()[0]["memory_peak"]), (5, None))

    def test_a_database_error_keeps_the_figures_for_the_next_tick(self):
        self.report(LINE)
        with mock.patch.object(self.db, "x", side_effect=sqlite3.OperationalError("locked")), \
                self.assertRaises(sqlite3.OperationalError):
            self.e._record_measurements()
        self.e._record_measurements()
        self.assertEqual(len(self.rows()), 1)

    def test_figures_do_not_change_placement(self):
        """Two workers have room for the next job, so a planner that looked at the figures could choose differently."""
        big = LINE.replace(b"memory_peak=3006477107", b"memory_peak=1")
        choices = []
        for on_m2, on_m3 in ((b"", b""), (LINE, big), (big, LINE)):
            self.setUp()
            for name in ("m2", "m3"):
                add_machine(self.db, name, slots=2)
            for machine, output in (("m2", on_m2), ("m3", on_m3)):
                if output:
                    self.db.x("INSERT INTO runner_measurements(runner,repo,machine,arch,workspace,ended_at,memory_peak,oom_kills)"
                              " VALUES(?,'alice/app',?,'x64','disk',?,?,3)",
                              ("past-" + machine, machine, NOW - 60, measure.parse(output)["memory_peak"]))
            self.report(on_m2)
            queue_job(self.g, "alice/app", 2)
            self.e.tick()
            spawned = [p["machine"] for p in self.e.last_plan if p["action"] == "spawn"]
            self.assertEqual(len(spawned), 1, self.e.last_plan)
            choices += spawned
        self.assertEqual(len(set(choices)), 1, choices)


class Workspace(unittest.TestCase):
    def test_kind_follows_the_runner_and_worker_settings(self):
        def kube(cfg, **worker):
            spec = {"in_cluster": True, "namespace": "cipool-runners", "slots": 1, **worker}
            return kubernetes.KubernetesBackend({"name": "c", "kind": "kubernetes", "backend": json.dumps(spec)}, cfg)
        read_only = {"read_only_root": True}
        self.assertEqual(machines.LocalExecutor({"kind": "local"}, {}).workspace(), "disk")
        self.assertEqual(machines.LocalExecutor({"kind": "local"}, read_only).workspace(), "memory")
        self.assertEqual(kube({}).workspace(), "disk")
        self.assertEqual(kube(read_only).workspace(), "memory")
        self.assertEqual(kube(read_only, scratch_medium="disk").workspace(), "disk")


if __name__ == "__main__":
    unittest.main()
