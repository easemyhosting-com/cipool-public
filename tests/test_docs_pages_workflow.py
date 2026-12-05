import unittest
from pathlib import Path


class DocsPagesWorkflowTests(unittest.TestCase):
    def test_publishes_on_main_push_and_keeps_manual_trigger(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/docs-pages.yml").read_text()
        triggers = workflow.split("\npermissions:", maxsplit=1)[0]

        self.assertIn("\n  push:\n    branches: [main]\n", triggers)
        self.assertIn("\n  workflow_dispatch:\n", triggers)
        self.assertNotIn("\n  pull_request:", triggers)


if __name__ == "__main__":
    unittest.main()
