"""SIMULATED: the label guarantee for small runners. GitHub's rule (a job may take a runner that has all the labels the
job asks for) is applied to CIPool's labels here; it was not tested against GitHub."""
import json, time, unittest

from cipool import capacity, maint, queue_rules, sizes, usage
from cipool.server import apply_change
from test_cipool import NOW, add_machine, add_repo, make_engine

MIB = 1024 * 1024


def own(run_id, job="test", attempt=1, index=0):
    return f"cipool-job-{run_id}-{attempt}-{job}-{index}"


def github_may_assign(job_labels, runner_labels):
    """GitHub's documented rule: every label the job asks for must be on the runner."""
    return {label.lower() for label in job_labels} <= {label.lower() for label in runner_labels}


class Setup(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        self.addCleanup(self.db._mem.close)
        self.e.cfg["sizes"] = {"enabled": True, "small_memory_mib": 1024}
        self.e.sizes = sizes.settings(self.e.cfg)
        self.e.placement_budget = capacity.limits({**capacity.DEFAULTS, "memory_mib_per_runner": 3072,
                                                   "reserve_memory_mib": 1024})
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=2)
        self.db.x("""UPDATE machines SET cpu_cores=8, cpu_load=0, ram_total_mib=16384, ram_available_mib=16384,
                     capacity_checked_at=?""", (NOW,))
        # Ten light runs of "test" measured on x64, approved small.
        for i in range(10):
            runner = f"cipool-m1-old-{i}"
            self.db.x("""INSERT INTO jobs(id,run_id,repo,workflow,job_name,labels,status,conclusion,runner_name,
                         created_at,started_at,completed_at) VALUES(?,?,?,'CI','test','[]','completed','success',?,?,?,?)""",
                      (100 + i, 10 + i, "alice/app", runner, NOW - 9000, NOW - 8900, NOW - 8800))
            self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,'gone',?)",
                      (runner, "m1", "alice/app", NOW - 9000))
            self.db.x("""INSERT INTO runner_measurements(runner,repo,machine,arch,workspace,ended_at,memory_limit,
                         memory_peak,oom_kills) VALUES(?,?,'m1','x64','disk',?,?,?,0)""",
                      (runner, "alice/app", NOW - 8800, 3072 * MIB, 300 * MIB))
        self.e.set_job_size("alice/app", "CI", "test", "small")

    def queue(self, jid, labels, run_id=None, name="test"):
        run_id = run_id or jid
        self.g.runs_.setdefault("alice/app", []).append({"id": run_id, "status": "queued", "name": "CI",
                                                         "event": "push",
                                                         "head_repository": {"full_name": "alice/app"}})
        self.g.jobs_.setdefault(run_id, []).append({
            "id": jid, "name": name, "status": "queued", "labels": list(labels), "html_url": "u",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 60))})

    def spawned(self):
        return {r["name"]: (r["size"], json.loads(r["labels"])) for r in self.db.q(
            "SELECT name, size, labels FROM runners WHERE state!='gone'")}


class OwnLabelContract(Setup):
    def test_a_job_asking_only_for_its_own_label_is_pool_demand(self):
        self.queue(1, [own(1)])
        self.queue(2, [own(999)], run_id=2)  # names another run: not this job's label
        self.e.collect()
        self.assertEqual([j["id"] for j in self.e.demand()], [1])
        self.assertEqual(usage.classify([own(1)], None, ["self-hosted", "fleet"]), "pool")

    def test_an_approved_job_gets_a_runner_with_only_its_own_label(self):
        self.queue(1, [own(1)])
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual((plan[0]["action"], plan[0]["size"]), ("spawn", "small"))
        [(size, labels)] = self.spawned().values()
        self.assertEqual((size, labels), ("small", [own(1)]))
        started = [c for c in self.sh.cmds if "docker run" in " ".join(c)]
        self.assertIn("--memory 1024m", " ".join(started[0]))

    def test_no_other_job_can_take_a_small_runner(self):
        small = [own(1)]
        others = [["self-hosted", "fleet"], ["self-hosted"], ["self-hosted", "fleet", own(2)], [own(2)],
                  ["self-hosted", "fleet", "linux", "x64"], [own(1, attempt=2)], [own(1, index=1)]]
        for labels in others:
            self.assertFalse(github_may_assign(labels, small), labels)
        self.assertTrue(github_may_assign([own(1)], small))
        # A standard runner, by contrast, can be taken by any shared-label job: that is why only standard runners
        # keep the shared labels.
        self.assertTrue(github_may_assign(["self-hosted", "fleet"], ["self-hosted", "fleet", "linux", "x64", own(1)]))

    def test_the_standard_contract_never_runs_small(self):
        for jid, labels in ((1, ["self-hosted", "fleet"]), (2, ["self-hosted", "fleet", own(2)])):
            self.queue(jid, labels)
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual({p["size"] for p in plan if p["action"] == "spawn"}, {"standard"})
        for size, labels in self.spawned().values():
            self.assertIn("fleet", labels)

    def test_a_label_two_waiting_jobs_share_is_never_small(self):
        # One reusable workflow called twice in a run gives two jobs the same label.
        self.queue(1, [own(1)], run_id=1)
        self.queue(2, [own(1)], run_id=1)
        self.e.collect()
        plan = self.e.dispatch()
        self.assertEqual({p.get("size") for p in plan if p["action"] == "spawn"}, {"standard"})

    def test_reusable_workflow_jobs_and_recorded_duplicates_are_never_small(self):
        job = {"repo": "alice/app", "workflow": "CI", "job_name": "call / test", "label_set": {own(1)},
               "exact": own(1), "run_id": 1}
        self.assertFalse(self.e._small_allowed(job))
        # Two jobs of one recorded run asked for the same label.
        for jid in (300, 301):
            self.db.x("""INSERT INTO jobs(id,run_id,repo,workflow,job_name,labels,status)
                         VALUES(?,77,'alice/app','CI','test',?,'completed')""", (jid, json.dumps([own(77)])))
        job.update(job_name="test", exact=own(77), label_set={own(77)}, run_id=77)
        self.assertFalse(self.e._small_allowed(job))
        # The same holds when only the other job, with the lower ID, is the one that shares its label.
        self.db.x("UPDATE jobs SET job_name='build' WHERE id=300")
        self.assertFalse(self.e._small_allowed(job))
        self.db.x("DELETE FROM jobs WHERE id=300")
        self.assertTrue(self.e._small_allowed(job))

    def test_partial_rerun_copies_do_not_disqualify_the_next_run(self):
        self.queue(1, [own(1)])
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at)
                     VALUES('cipool-m1-original','m1','alice/app','gone',?)""", (NOW - 300,))
        start, end = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - n)) for n in (50, 25))
        # A partial re-run lists an unchanged completed job under a new ID each time.
        for jid in (300, 301, 302):
            self.queue(jid, [own(77)], run_id=77)
            self.g.jobs_[77][-1].update(status="completed", conclusion="success", runner_name="cipool-m1-original",
                                       started_at=start, completed_at=end)
            self.e.collect()
            self.g.jobs_[77].clear()
        self.assertEqual(len(self.db.q("SELECT id FROM jobs WHERE run_id=77")), 3)
        self.assertEqual(self.e.dispatch()[0]["size"], "small")

        # A different execution or uncertain identity must still force standard.
        for field, value in (("runner_name", "cipool-m1-old-1"), ("runner_name", None), ("started_at", None),
                             ("completed_at", NOW), ("job_name", "build"), ("workflow", "Other"),
                             ("conclusion", "failure"), ("status", "in_progress")):
            with self.subTest(field=field):
                original = self.db.one("SELECT * FROM jobs WHERE id=300")[field]
                self.db.x(f"UPDATE jobs SET {field}=? WHERE id=300", (value,))
                self.assertEqual(self.e.dispatch()[0]["size"], "standard")
                self.db.x(f"UPDATE jobs SET {field}=? WHERE id=300", (original,))
        self.db.x("UPDATE jobs SET runner_name='unknown' WHERE run_id=77")
        self.assertEqual(self.e.dispatch()[0]["size"], "standard")

    def test_extra_labels_in_the_registration_fail_closed_to_standard(self):
        self.g.jit_extra_labels = ["self-hosted"]  # as if GitHub added default labels to the runner
        self.queue(1, [own(1)])
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertFalse([c for c in self.sh.cmds if "docker run" in " ".join(c)], "nothing may start")
        row = self.db.one("SELECT never_launched, runner_id FROM runners WHERE size='small'")
        self.assertEqual(row["never_launched"], 1)
        self.assertEqual(self.db.one("SELECT kind FROM alerts WHERE resolved_at IS NULL")["kind"], "small-labels")
        # The next pass starts it standard, with the shared labels its job does not need but does not mind.
        self.db.x("UPDATE runners SET state='gone' WHERE size='small'")
        plan = self.e.dispatch(apply=True)
        self.assertEqual((plan[0]["action"], plan[0]["size"]), ("spawn", "standard"))

    def test_mixed_sizes_on_one_worker(self):
        self.assertIsNone(apply_change(self.db, "machine", {"name": "m1", "accepts": "standard:1,small:1"}))
        self.queue(1, ["self-hosted", "fleet"], name="build")
        self.queue(2, ["self-hosted", "fleet"], name="build2")
        self.queue(3, [own(3)])
        self.e.collect()
        plan = {p["job_id"]: p for p in self.e.dispatch(apply=True)}
        self.assertEqual((plan[1]["action"], plan[1]["size"]), ("spawn", "standard"))
        self.assertEqual(plan[2]["action"], "wait")
        self.assertEqual((plan[3]["action"], plan[3]["size"]), ("spawn", "small"))
        self.assertEqual(sorted(size for size, _ in self.spawned().values()), ["small", "standard"])

    def test_a_saved_worker_rule_holds_nothing_back_while_sizes_are_off(self):
        self.assertIsNone(apply_change(self.db, "machine", {"name": "m1", "accepts": "small:2"}))
        self.e.sizes = {**self.e.sizes, "enabled": False}
        self.queue(1, ["self-hosted", "fleet"], name="build")
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual((plan[0]["action"], plan[0]["size"]), ("spawn", "standard"))

    def test_a_small_only_worker_never_takes_a_heavy_job(self):
        self.assertIsNone(apply_change(self.db, "machine", {"name": "m1", "accepts": "small:2"}))
        self.queue(1, ["self-hosted", "fleet"], name="build")
        self.queue(2, [own(2)])
        self.e.collect()
        plan = {p["job_id"]: p for p in self.e.dispatch(apply=True)}
        self.assertEqual(plan[1]["action"], "wait")
        self.assertEqual(plan[2]["size"], "small")

    def test_after_a_kill_the_rerun_starts_standard(self):
        self.db.x("UPDATE job_sizes SET size='standard', reverted_at=?, reason='it ran out of memory'", (NOW,))
        self.queue(1, [own(1, attempt=2)])
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["size"], "standard")
        [(size, labels)] = self.spawned().values()
        self.assertIn(own(1, attempt=2), labels)


class WorkflowPatch(unittest.TestCase):
    def test_own_label_contract(self):
        text = "jobs:\n  test:\n    runs-on: ubuntu-latest\n"
        new, changed = maint.patch(text, own=True)
        self.assertEqual(changed, [3])
        self.assertIn("format('[\"cipool-job-{0}-{1}-test-{2}\"]', github.run_id, github.run_attempt, "
                      "strategy.job-index)", new)
        self.assertIn("'\"ubuntu-latest\"'", new)
        # Lines with the standard or the exact contract are upgraded too.
        for start in (maint.patch(text)[0], maint.patch(text, exact=True)[0]):
            self.assertEqual(maint.patch(start, own=True)[0], new)
        self.assertEqual(queue_rules.EXACT_LABEL.fullmatch(own(5)) is not None, True)


if __name__ == "__main__":
    unittest.main()
