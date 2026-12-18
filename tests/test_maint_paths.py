"""SIMULATED: fleet maintenance with a fake shell. No SSH or Docker."""
import json, os, sys, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import live, maint
from test_cipool import FakeShell, add_machine, make_engine


class FailingPull(FakeShell):
    def __call__(self, cmd, input=None, timeout=60):
        if "docker pull" in " ".join(cmd):
            self.cmds.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="manifest unknown\n")
        return super().__call__(cmd, input, timeout)


class Maintain(unittest.TestCase):
    def test_maintenance_uses_approved_daemon_until_drained(self):
        e, db, _, sh = make_engine()
        self.addCleanup(db._mem.close)
        add_machine(db, "m1")
        db.put(live.DOCKER, json.dumps({"m1": ["unix:///approved.sock", "fixture"]}))
        for state in ("live", "draining", "drained"):
            if state == "draining":
                live.dry(db)
                db.x("INSERT INTO runners(name,machine,state,spawned_at) VALUES('r1','m1','starting',0)")
            if state == "drained":
                db.x("UPDATE runners SET state='gone'")
            sh.cmds.clear()
            maint.maintain(db, e.cfg, sh, apply=True)
            commands = [argv[-1] for argv in sh.cmds if "docker " in argv[-1]]
            self.assertEqual(len(commands), 3)
            for command in commands:
                self.assertEqual("export DOCKER_HOST=unix:///approved.sock" in command, state != "drained")
                self.assertEqual("fixture|linux|rootless" in command, state != "drained")

    def test_invalid_approval_or_runtime_cannot_fall_back_to_another_store(self):
        e, db, _, sh = make_engine()
        self.addCleanup(db._mem.close)
        add_machine(db, "m1")
        db.live_guard = lambda: live.active(e.cfg, db)
        for value, runtime in (({}, "docker"), ({"m1": ["unix:///bad.sock"]}, "docker"),
                               ({"m1": ["unix:///approved.sock", "fixture"]}, "podman")):
            db.put(live.DOCKER, json.dumps(value))
            db.x("UPDATE machines SET container_runtime=?", (runtime,))
            rows = maint.maintain(db, e.cfg, sh, apply=True)
            self.assertIn("approval invalid", rows[0]["docker"])
            self.assertEqual(sh.cmds, [])
        live.dry(db)
        db.put(live.DOCKER, "{}")
        db.x("UPDATE machines SET container_runtime='docker'")
        db.x("INSERT INTO runners(name,machine,state,spawned_at) VALUES('r1','m1','starting',0)")
        maint.maintain(db, e.cfg, sh, apply=True)
        self.assertEqual(sh.cmds, [])

    def test_apply_without_image_does_nothing(self):
        e, db, _, sh = make_engine()
        self.addCleanup(db._mem.close)
        add_machine(db, "m1")
        e.cfg["runner"]["image"] = ""
        rows = maint.maintain(db, e.cfg, sh, apply=True)
        self.assertEqual(rows, [{"machine": "fleet", "disk": "", "docker": "",
                                 "actions": ["configure a pinned runner image first"]}])
        self.assertEqual(sh.cmds, [])

    def test_apply_refuses_unpinned_image(self):
        e, db, _, sh = make_engine()
        self.addCleanup(db._mem.close)
        add_machine(db, "m1")
        for image in ("registry.example/runner:latest", "registry.example/runner", "x@sha256:short"):
            with self.subTest(image=image):
                e.cfg["runner"]["image"] = image
                rows = maint.maintain(db, e.cfg, sh, apply=True)
                self.assertEqual(rows[0]["actions"], ["configure a pinned runner image first"])
        self.assertEqual(sh.cmds, [])
        # The report alone never needs an image.
        self.assertEqual([r["machine"] for r in maint.maintain(db, e.cfg, sh, apply=False)], ["m1"])

    def test_machine_filter_and_failed_pull_reported(self):
        e, db, _, _ = make_engine()
        self.addCleanup(db._mem.close)
        add_machine(db, "m1")
        add_machine(db, "m2")
        add_machine(db, "m3", online=0)
        sh = FailingPull()
        rows = maint.maintain(db, e.cfg, sh, apply=True, machine="m2")
        self.assertEqual([r["machine"] for r in rows], ["m2"])
        self.assertEqual(rows[0]["actions"][0], "pull image: failed: manifest unknown")
        self.assertEqual(rows[0]["actions"][1], "remove dead runner containers: ok")
        self.assertEqual(len(sh.cmds), 4, "only the selected machine is touched")


if __name__ == "__main__":
    unittest.main()
