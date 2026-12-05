import unittest
from pathlib import Path


class DocsPagesWorkflowTests(unittest.TestCase):
    def test_publishes_on_main_push_and_keeps_manual_trigger(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/docs-pages.yml").read_text()
        triggers = workflow.split("\npermissions:", maxsplit=1)[0]

        self.assertIn("\n  workflow_dispatch:\n", triggers)
        self.assertIn("\n  push:\n    branches: [main]\n", triggers)
        self.assertNotIn("\n  pull_request:", triggers)

    def test_docs_keep_replay_and_host_key_alias_boundaries_explicit(self):
        root = Path(__file__).resolve().parents[1]
        features = (root / "docs/FEATURES.md").read_text()
        worker_guide = (root / "docs/guides/linux-worker.md").read_text()

        replay = next(line for line in features.splitlines() if line.startswith("| RTE-03 |"))
        self.assertIn("eligible non-deploy jobs", replay)
        self.assertIn("deploy-class jobs are always excluded", replay)
        self.assertIn("RTE-03 may be considered only as an explicit opt-in exception", features)
        self.assertIn("remain unchanged and are reported as blocked", features)
        self.assertIn("HostKeyAlias", worker_guide)
        self.assertIn("worker.alias.scan", worker_guide)
        onboarding = (root / "docs/ONBOARDING.md").read_text()
        self.assertIn("ssh-keyscan -p PORT", onboarding)
        self.assertIn("literal\n   alias, without the port", onboarding)
        self.assertIn("[HOSTNAME]:PORT", onboarding)
        self.assertNotIn("[ALIAS]:PORT", onboarding)


if __name__ == "__main__":
    unittest.main()
