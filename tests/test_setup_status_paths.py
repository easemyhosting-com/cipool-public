"""SIMULATED: connector status for a configured App with no accounts. No network."""
import os, sys, unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import setup_status as ss
from test_setup_status import by_id, cfg, snapshot


class NoAccounts(unittest.TestCase):
    def test_configured_app_without_accounts_asks_for_billing(self):
        got = by_id(ss.integrations(snapshot(configured=True), cfg(), {}))
        self.assertEqual(got["github_app"]["status"], ss.CONFIGURED)
        self.assertEqual(got["github_app"]["summary"], "0 accounts with App access · 0 private repos")
        self.assertEqual(got["billing"]["status"], ss.NEEDS_ACTION)
        self.assertEqual(got["billing"]["summary"], "No accounts yet")
        self.assertEqual(got["billing"]["action"], "authorize_billing")


if __name__ == "__main__":
    unittest.main()
