"""Priority and worker choices per profile, repository, branch and job, and runners reserved for one job.

Simulated: GitHub (FakeGitHub) and the workers (FakeShell). These exercise the real collect and dispatch code.
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from cipool import engine, maint, queue_rules, recommend
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job

FLEET = ("self-hosted", "fleet")


class QueueRules(unittest.TestCase):
    EXACT = False  # whether queued jobs ask for their own label

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        for repo in ("alice/app", "alice/web", "bob/site"):
            add_repo(self.db, repo)
        add_machine(self.db, "big", slots=1)
        add_machine(self.db, "small", slots=1)

    def queue(self, jid, repo="alice/app", branch="main", exact=None, created=NOW - 60):
        exact = self.EXACT if exact is None else exact
        labels = (*FLEET, f"cipool-job-{jid}-test-0") if exact else FLEET
        queue_job(self.g, repo, jid, labels=labels, created=created)
        self.g.runs_[repo][-1]["head_branch"] = branch

    def dispatch(self, apply=True):
        self.e.collect()
        return {p["job_id"]: p for p in self.e.dispatch(apply=apply)}

    def order(self):
        self.e.collect()
        return [j["id"] for j in self.e.demand()]

    def rule(self, *args, **kwargs):
        self.e.set_queue_rule(*args, **kwargs)

    def test_the_most_specific_priority_goes_first(self):
        self.queue(1, "bob/site")
        self.queue(2, "alice/web")
        self.queue(3, "alice/app")
        self.queue(4, "alice/app", "feature")
        self.queue(5, "alice/app", "feature")
        self.db.x("UPDATE repos SET priority=9 WHERE full_name='bob/site'")
        self.assertEqual(self.order()[0], 1)
        self.rule("owner", "alice", prioritized=True)
        self.rule("repo", "alice/app", prioritized=True)
        self.rule("branch", "alice/app", "feature", prioritized=True)
        self.assertIsNone(self.e.prioritize(5, True))
        self.assertEqual(self.order(), [5, 4, 3, 2, 1])
        shown = {j["id"]: j["boost_scope"] for j in self.e.snapshot()["queue"]}
        self.assertEqual(shown, {5: "job", 4: "branch", 3: "repo", 2: "owner", 1: ""})
        for args in (("owner", "alice"), ("repo", "alice/app"), ("branch", "alice/app", "feature")):
            self.rule(*args, prioritized=False)
        self.assertEqual(self.order(), [5, 1, 2, 3, 4])
        self.assertEqual(self.db.q("SELECT * FROM queue_rules"), [])

    def test_a_later_job_inherits_its_branch_priority(self):
        self.queue(1, created=NOW - 900)
        self.queue(2, branch="feature")
        self.order()
        self.rule("branch", "alice/app", "feature", prioritized=True)
        self.queue(3, branch="feature", created=NOW - 1)
        self.assertEqual(self.order(), [2, 3, 1])

    def test_prefer_falls_back_and_only_waits(self):
        self.queue(1)
        self.queue(2)
        self.order()
        self.rule("repo", "alice/app", mode="prefer", machine="small")
        plan = self.dispatch()
        self.assertEqual([plan[1]["machine"], plan[2]["machine"]], ["small", "big"])

    def test_only_waits_for_its_worker_and_leaves_the_others_to_other_jobs(self):
        self.queue(1)
        self.queue(2)
        self.queue(3, "bob/site")
        self.order()
        self.rule("repo", "alice/app", mode="only", machine="small")
        plan = self.dispatch()
        self.assertEqual((plan[1]["action"], plan[1]["machine"]), ("spawn", "small"))
        self.assertEqual((plan[3]["action"], plan[3]["machine"]), ("spawn", "big"))
        self.assertEqual(plan[2]["action"], "wait")
        self.assertIn("Waiting for small only.", plan[2]["reason"])

    def test_the_most_specific_worker_choice_wins_and_admission_still_applies(self):
        self.queue(1)
        self.order()
        self.rule("owner", "alice", mode="only", machine="small")
        self.rule("job", 1, mode="only", machine="big")
        self.assertEqual(self.dispatch(apply=False)[1]["machine"], "big")
        self.db.x("UPDATE machines SET allowed='bob' WHERE name='big'")
        self.assertEqual(self.dispatch(apply=False)[1]["action"], "wait")
        self.db.x("UPDATE machines SET allowed='', enabled=0 WHERE name='big'")
        self.assertEqual(self.dispatch(apply=False)[1]["action"], "wait")
        self.rule("job", 1, mode="any")
        self.assertEqual(self.dispatch(apply=False)[1]["machine"], "small")

    def test_a_job_that_insists_on_a_worker_is_not_covered_elsewhere(self):
        self.queue(1)
        self.assertEqual(self.dispatch()[1]["machine"], "big")
        self.queue(2, branch="feature")
        self.e.collect()
        self.rule("branch", "alice/app", "feature", mode="only", machine="small")
        plan = self.dispatch()
        self.assertEqual((plan[1]["action"], plan[2]["action"], plan[2]["machine"]), ("covered", "spawn", "small"))
        # Nothing more starts on later passes, whichever job is looked at first.
        for boosted in (1, 2):
            self.assertIsNone(self.e.prioritize(boosted, True))
            self.assertEqual({p["action"] for p in self.dispatch().values()}, {"covered"})
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM runners")["n"], 2)

    def test_a_preferring_job_does_not_claim_the_runner_another_job_insists_on(self):
        self.db.x("UPDATE machines SET slots=4")
        self.queue(1)
        self.order()
        self.rule("job", 1, mode="only", machine="small")
        self.assertEqual(self.dispatch()[1]["machine"], "small")
        self.queue(2, branch="feature")
        self.e.collect()
        self.assertIsNone(self.e.prioritize(2, True))
        self.rule("branch", "alice/app", "feature", mode="prefer", machine="small")
        plan = self.dispatch()
        self.assertEqual((plan[1]["action"], plan[2]["action"]), ("covered", "spawn"))
        self.assertEqual({p["action"] for p in self.dispatch().values()}, {"covered"})
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM runners")["n"], 2)

    def test_a_worker_removed_during_the_change_is_not_chosen(self):
        self.db.x("UPDATE machines SET enabled=0 WHERE name='small'")
        with mock.patch.object(self.e, "_refuse_untagged", autospec=True) as check:
            check.side_effect = lambda name: self.e.remove_worker(name) if check.call_count == 1 else None
            with self.assertRaisesRegex(ValueError, "registered worker"):
                self.rule("repo", "alice/app", mode="only", machine="small")
        self.assertEqual(self.db.q("SELECT * FROM queue_rules"), [])

    def test_a_worker_untagged_during_the_change_is_not_chosen(self):
        self.e.worker_tags = ("tag:ci",)
        self.db.x("UPDATE machines SET kind='ssh', node_id='n1', tags='[\"tag:ci\"]' WHERE name='small'")
        real, calls = self.e._refuse_untagged, []

        def check(name):
            real(name)
            if not calls:
                self.db.x("UPDATE machines SET tags='[]' WHERE name=?", (name,))
            calls.append(name)
        with mock.patch.object(self.e, "_refuse_untagged", check), self.assertRaisesRegex(ValueError, "Tag small"):
            self.rule("repo", "alice/app", mode="only", machine="small")
        self.assertEqual(self.db.q("SELECT * FROM queue_rules"), [])

    def test_a_pruned_worker_drops_its_choices(self):
        self.rule("repo", "alice/app", mode="only", machine="small")
        self.db.x("DELETE FROM machines WHERE name='small'")
        self.queue(1)
        self.assertEqual(self.dispatch()[1]["machine"], "big")

    def test_removing_a_worker_drops_its_choices_and_keeps_priorities(self):
        self.rule("repo", "alice/app", mode="only", machine="small")
        self.rule("owner", "bob", mode="only", machine="small")
        self.rule("owner", "bob", prioritized=True)
        self.db.x("UPDATE machines SET enabled=0 WHERE name='small'")
        self.e.remove_worker("small")
        rows = self.db.q("SELECT scope, target, prioritized, machine FROM queue_rules")
        self.assertEqual(rows, [{"scope": "owner", "target": "bob", "prioritized": 1, "machine": ""}])

    def test_refuses_unknown_targets_and_malformed_choices(self):
        self.queue(1)
        self.order()
        for args, kwargs in (
            (("team", "alice"), {"prioritized": True}), (("owner", "carol"), {"prioritized": True}),
            (("repo", "alice/none"), {"prioritized": True}), (("branch", "alice/app", "none"), {"prioritized": True}),
            (("branch", "alice/app"), {"prioritized": True}), (("repo", "alice/app", "main"), {"prioritized": True}),
            (("job", 99), {"prioritized": True}), (("job", "1"), {"prioritized": True}),
            (("job", 99), {"mode": "only", "machine": "big"}), (("repo", "alice/app"), {}),
            (("repo", "alice/app"), {"prioritized": True, "mode": "any"}),
            (("repo", "alice/app"), {"mode": "only", "machine": "none"}),
            (("repo", "alice/app"), {"mode": "only"}), (("repo", "alice/app"), {"mode": "best", "machine": "big"}),
            (("branch", "alice/app", 5), {"prioritized": True}),
        ):
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                self.rule(*args, **kwargs)
        self.assertEqual(self.db.q("SELECT * FROM queue_rules"), [])
        self.rule("repo", "alice/none", prioritized=False)  # undoing is always allowed

    def test_job_choices_are_forgotten_after_the_job(self):
        self.queue(1)
        self.order()
        self.rule("job", 1, mode="prefer", machine="big")
        self.assertEqual(self.e.snapshot()["queue_rules"], [])
        self.g.jobs_[1][0]["status"] = "completed"
        self.queue(2)
        self.order()
        self.rule("repo", "alice/app", prioritized=True)
        self.assertEqual([r["scope"] for r in self.db.q("SELECT scope FROM queue_rules")], ["repo"])


class ExactRunners(QueueRules):
    """The scenarios above with jobs that ask for their own label, and what only such jobs guarantee."""
    EXACT = True

    def labels(self):
        return [set(json.loads(r["labels"])) for r in self.db.q("SELECT labels FROM runners WHERE state!='gone'")]

    def test_the_prioritized_jobs_runner_is_reserved_for_it(self):
        self.db.x("UPDATE machines SET enabled=0 WHERE name='small'")
        self.queue(1, created=NOW - 900)
        self.queue(2, branch="feature")
        self.e.collect()
        self.rule("branch", "alice/app", "feature", prioritized=True)
        plan = self.dispatch()
        self.assertEqual((plan[2]["action"], plan[1]["action"]), ("spawn", "wait"))
        self.assertIn("cipool-job-2-test-0", self.labels()[0])
        self.assertNotIn("cipool-job-1-test-0", self.labels()[0])
        # Undoing the priority does not let the older job claim the runner that only job 2 can take.
        self.rule("branch", "alice/app", "feature", prioritized=False)
        again = self.dispatch()
        self.assertEqual((again[2]["action"], again[1]["action"]), ("covered", "wait"))

    def test_a_plain_job_does_not_count_on_a_reserved_runner(self):
        self.queue(1)
        self.dispatch()
        self.queue(2, exact=False, created=NOW - 900)
        plan = self.dispatch()
        self.assertEqual((plan[1]["action"], plan[2]["action"]), ("covered", "spawn"))

    def test_another_runs_label_is_not_accepted(self):
        queue_job(self.g, "alice/app", 1, labels=(*FLEET, "cipool-job-999-test-0"))
        self.assertEqual(self.dispatch()[1]["action"], "wait")
        self.assertEqual(self.labels(), [])
        self.assertIsNone(queue_rules.exact_label({"cipool-job-1-a b"}, 1))
        self.assertIsNone(queue_rules.exact_label({"cipool-job-1-test-0"}, None))

    def test_an_idle_reserved_runner_is_removed_once_its_job_is_gone(self):
        self.queue(1)
        self.dispatch()
        self.queue(2)
        self.e.collect()
        self.db.x("UPDATE runners SET state='idle', seen_at=?, spawned_at=?", (NOW, NOW - self.e.cfg["idle_timeout_s"] - 1))
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "idle", "job 1 still needs it")
        self.g.jobs_[1][0]["status"] = "completed"
        self.e.collect()
        self.e.reap(apply=True)
        self.assertNotEqual(self.db.one("SELECT state FROM runners")["state"], "idle", "job 2 cannot use it")

    def test_the_snapshot_says_which_jobs_are_exact(self):
        self.queue(1)
        self.queue(2, exact=False)
        self.e.collect()
        self.assertEqual({j["id"]: j["exact"] for j in self.e.snapshot()["queue"]}, {1: True, 2: False})

    def test_only_holds_for_a_label_two_waiting_jobs_share(self):
        self.queue(1)
        self.assertEqual(self.dispatch()[1]["machine"], "big")
        self.g.jobs_[1].append({**self.g.jobs_[1][0], "id": 2})
        self.e.collect()
        self.rule("job", 1, mode="only", machine="small")
        plan = self.dispatch()
        self.assertEqual((plan[1]["action"], plan[1]["machine"], plan[2]["action"]), ("spawn", "small", "covered"))
        self.assertEqual({p["action"] for p in self.dispatch().values()}, {"covered"})

    def test_a_label_two_waiting_jobs_share_is_not_exact(self):
        self.queue(1)
        self.g.jobs_[1].append({**self.g.jobs_[1][0], "id": 2})
        self.e.collect()
        self.assertEqual({j["id"]: j["exact"] for j in self.e.snapshot()["queue"]}, {1: False, 2: False})


class ExactContract(unittest.TestCase):
    WORKFLOW = """on: push
jobs:
  unit_tests:
    strategy:
      matrix:
        os: [a, b]
    runs-on: ubuntu-latest
    steps:
      - run: true
  package:  # comment
    runs-on: windows-latest
  lint:
    runs-on: "ubuntu-24.04"
"""

    def evaluate(self, line, ci_runner, run_id, index):
        """What GitHub's format, join and fromJSON make of the pool branch of the expression."""
        template = re.search(r"format\('(.*?)', join", line).group(1)
        joined = '","'.join(json.loads(ci_runner))
        return json.loads(template.replace("{0}", joined).replace("{1}", str(run_id)).replace("{2}", "3")
                          .replace("{3}", str(index)))

    def test_patch_names_each_job_and_the_controller_accepts_the_label(self):
        text, changed = maint.patch(self.WORKFLOW, exact=True)
        self.assertEqual(changed, [7, 13])
        lines = text.splitlines()
        labels = self.evaluate(lines[6], '["self-hosted","fleet"]', 77, 1)
        self.assertEqual(labels, ["self-hosted", "fleet", "cipool-job-77-3-unit_tests-1"])
        self.assertEqual(queue_rules.exact_label(labels, 77), "cipool-job-77-3-unit_tests-1")
        self.assertIn("cipool-job-{1}-{2}-lint-{3}", lines[12])
        self.assertIn("""|| '"ubuntu-24.04"')""", lines[12])
        self.assertEqual([r["kind"] for r in maint.lint(text)], ["routed", "other", "routed"])
        self.assertEqual(maint.patch(text, exact=True)[1], [], "idempotent")

    def test_patch_never_uses_another_jobs_id(self):
        for key, job in (('"test":', "test"), ("'test':", "test"), ("test :", "test"), ("? test", None), ("bad id:", None)):
            with self.subTest(key=key):
                text = f"jobs:\n  build:\n    runs-on: ubuntu-latest\n  {key}\n    needs:\n    - build\n    runs-on: ubuntu-latest\n"
                patched, changed = maint.patch(text, exact=True)
                self.assertEqual(changed, [3, 7] if job else [3])
                if job:
                    self.assertIn("cipool-job-{1}-{2}-test-{3}", patched.splitlines()[6])

    def test_every_patched_job_id_gets_a_label_the_controller_accepts(self):
        for length, patched in ((100, True), (101, False)):
            text, changed = maint.patch(f"jobs:\n  {'j' * length}:\n    runs-on: ubuntu-latest\n", exact=True)
            self.assertEqual(bool(changed), patched)
            if patched:
                label = self.evaluate(text.splitlines()[2], '["self-hosted","fleet"]', 10 ** 19, 255)[-1]
                self.assertEqual(queue_rules.exact_label([label], 10 ** 19), label)

    def test_patch_upgrades_the_standard_contract(self):
        standard, _ = maint.patch(self.WORKFLOW)
        self.assertNotIn("cipool-job", standard)
        self.assertEqual(maint.patch(standard, exact=True)[0], maint.patch(self.WORKFLOW, exact=True)[0])
        with open(os.path.join(os.path.dirname(__file__), "..", "skills", "cipool-onboard-repo", "SKILL.md")) as guide:
            line = next(x for x in guide if x.startswith("runs-on:"))
        text, changed = maint.patch("jobs:\n  test:\n    " + line, exact=True)
        self.assertEqual(changed, [3])
        self.assertIn("""|| '"ubuntu-24.04"')""", text)

    def test_patch_routes_scheduled_runs_and_upgrades_every_older_event_test(self):
        listed = maint.EVENTS.split("'")[1]
        self.assertEqual(tuple(json.loads(listed)), engine.TRUSTED_EVENTS)
        standard = maint.patch(self.WORKFLOW)[0]
        self.assertIn(maint.EVENTS, standard)
        exact, own = maint.patch(self.WORKFLOW, exact=True)[0], maint.patch(self.WORKFLOW, own=True)[0]
        for events in maint.OTHER_EVENTS:
            with self.subTest(events=events):
                older = standard.replace(maint.EVENTS, events)
                self.assertNotEqual(older, standard)
                self.assertEqual(maint.patch(older, exact=True)[0], exact)
                self.assertEqual(maint.patch(older, own=True)[0], own)
                self.assertEqual(maint.patch(exact.replace(maint.EVENTS, events), own=True)[0], own)
                self.assertEqual(maint.patch(exact.replace(maint.EVENTS, events), exact=True)[0], exact)
                self.assertEqual(maint.patch(own.replace(maint.EVENTS, events), own=True)[0], own)
                self.assertEqual(maint.patch(older)[0], older if "schedule" in events else standard)
        self.assertEqual(maint.patch(own, exact=True), (own, []), "never back to the shared labels")
        for text, options in ((standard, {}), (exact, {"exact": True}), (own, {"own": True})):
            self.assertEqual(maint.patch(text, **options), (text, []), "idempotent")


class WorkerTimes(unittest.TestCase):
    def test_compare_reports_the_median_on_each_worker(self):
        def row(kind, seconds, machine=None):
            return {"kind": kind, "minutes": 1, "run_seconds": seconds, "queue_seconds": 1, "repo": "alice/app",
                    "workflow": "CI", "job_name": "test", "machine": machine}
        rows = [row("linux", 60), row("pool", 100, "big"), row("pool", 200, "small"), row("pool", 300, "small"), row("pool", 50)]
        job = recommend.compare(rows, {"linux": 0.008})["jobs"][0]
        self.assertEqual(job["workers"], [{"worker": "big", "timed_runs": 1, "run_p50_seconds": 100},
                                          {"worker": "small", "timed_runs": 2, "run_p50_seconds": 250}])


if __name__ == "__main__":
    unittest.main()
