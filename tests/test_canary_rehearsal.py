"""Exercise the fixture check in a disposable local repository without any GitHub credentials."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from cipool import maint
from scripts.check_canary import TEMPLATE, WORKFLOW, check


class CanaryFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q")
        self.workflow = self.repo / WORKFLOW
        self.workflow.parent.mkdir(parents=True)
        self.workflow.write_bytes(TEMPLATE.read_bytes())
        self.reviewed = self.commit()

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", *args],
            cwd=self.repo, env=env,
        ).decode().strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "Synthetic canary fixture")
        return self.git("rev-parse", "HEAD")

    def test_exact_fixture_uses_the_supported_routing_contract(self):
        check(self.repo, self.reviewed)
        text = TEMPLATE.read_text()
        self.assertEqual([row["kind"] for row in maint.lint(text)], ["routed"])
        self.assertIn(maint.CONTRACT % '"ubuntu-latest"', text)
        self.assertIn("\non:\n  workflow_dispatch:\n\n", text)
        self.assertIn("\npermissions: {}\n", text)
        self.assertNotIn("uses:", text)

    def test_an_additional_matching_workflow_or_a_stale_review_is_refused(self):
        self.workflow.with_name("another.yaml").write_bytes(TEMPLATE.read_bytes())
        changed = self.commit()
        with self.assertRaisesRegex(ValueError, "HEAD"):
            check(self.repo, self.reviewed)
        with self.assertRaisesRegex(ValueError, "only"):
            check(self.repo, changed)

    def test_changed_trigger_is_refused_even_at_the_requested_commit(self):
        self.workflow.write_text(TEMPLATE.read_text().replace("workflow_dispatch:", "push:"))
        with self.assertRaisesRegex(ValueError, "unmodified"):
            check(self.repo, self.commit())

    def test_matching_content_with_executable_mode_is_refused(self):
        self.git("update-index", "--chmod=+x", WORKFLOW)
        self.git("commit", "-qm", "Mark the workflow executable")
        with self.assertRaisesRegex(ValueError, "regular file"):
            check(self.repo, self.git("rev-parse", "HEAD"))

    def test_symbolic_and_abbreviated_revisions_are_refused(self):
        for revision in ("HEAD", self.reviewed[:10], "--help"):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, "full reviewed"):
                check(self.repo, revision)
