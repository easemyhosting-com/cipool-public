"""Offline GitHub and HTTPS fixtures for the Demo Lab publisher."""

import hashlib
import hmac
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock, patch

from cipool import demo_lab as demo
from cipool.db import DB

SHA = "ab" * 20
STAMP = "2025-01-01T00:00:00Z"


class DemoLab(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "state.db")
        self.key = secrets.token_bytes(32)
        keyfile = Path(tmp.name) / "key"
        keyfile.write_bytes(self.key)
        self.mapping = {"project": "demo-app", "repo": "Acme/Example", "base": "release/v1", "enabled": True}
        self.section = {
            "origin": "https://intake.example.org",
            "producer_key_file": str(keyfile),
            "repositories": [self.mapping],
        }
        self.now = 1735689600
        self.e = SimpleNamespace(
            db=DB(self.path), gh=Mock(), now=lambda: self.now, cfg={"demo_lab": self.section}
        )
        self.pr = {
            "number": 7,
            "state": "closed",
            "draft": False,
            "merged_at": STAMP,
            "updated_at": STAMP,
            "merge_commit_sha": SHA.upper(),
            "base": {"repo": {"full_name": "acme/example"}, "ref": "release/v1"},
        }
        self.e.gh.request.return_value = 200, [self.pr]
        self.connection = self.enterContext(patch.object(demo, "_DeadlineConnection"))
        self.client = self.connection.return_value
        self.ack(201)
        self.logs = self.enterContext(self.assertLogs(demo.LOG, level="INFO"))

    def ack(self, status, **changes):
        data = {"project": "demo-app", "event": SHA, "deduplicated": status == 200}
        data.update(changes)
        response = self.client.getresponse.return_value.__enter__.return_value
        response.status = status
        response.length = None
        response.read.return_value = json.dumps(data).encode()

    def cycle(self):
        stop = MagicMock()
        stop.is_set.return_value = False
        stop.wait.side_effect = lambda _: setattr(stop.is_set, "return_value", True)
        demo.serve(self.e, stop)

    def row(self):
        rows = self.e.db.q("SELECT * FROM demo_merges")
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_real_list_shape_signed_bytes_and_duplicate_delivery(self):
        self.cycle()
        self.cycle()
        self.e.gh.require_private_repo.assert_called_with("Acme", "Acme/Example", deadline=ANY)
        self.assertIn("/pulls?state=closed&base=release%2Fv1", self.e.gh.request.call_args.args[2])
        self.connection.assert_called_once_with(
            "intake.example.org", port=None, deadline=ANY, before_send=None, cap=10
        )
        self.client.request.assert_called_once()
        method, path, body, headers = self.client.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/merges"))
        self.assertEqual(json.loads(body), {"project": "demo-app", "repo": "Acme/Example", "merge_sha": SHA})
        self.assertFalse(body.endswith(b"\n"))
        signed = b"POST\n/v1/merges\n1735689600\n" + body
        signature = hmac.new(self.key, signed, hashlib.sha256).hexdigest()
        self.assertEqual(
            headers,
            {
                "Content-Type": "application/json",
                "X-Demo-Timestamp": str(self.now),
                "X-Demo-Signature": "sha256=" + signature,
            },
        )
        self.assertNotIn(signature, str(self.logs.output))
        row = self.row()
        self.assertEqual(
            (row["pr"], row["base"], row["merged_at"], row["published_at"], row["attempts"]),
            (7, "release/v1", STAMP, self.now, 1),
        )
        self.assertIn("publish_success_new", str(self.logs.output))

    def test_timeout_restart_replays_without_github_and_deduplicates(self):
        self.client.getresponse.side_effect = TimeoutError("sensitive")
        self.cycle()
        due = self.row()["next_attempt_at"]
        self.assertGreater(due, self.now)
        self.e.db.close()
        self.e.db = DB(self.path)
        self.e.gh.request.side_effect = OSError("sensitive")
        self.client.getresponse.side_effect = None
        self.ack(200)
        self.cycle()
        self.client.request.assert_called_once()
        self.now += 61
        self.cycle()
        first, second = self.client.request.call_args_list
        self.assertEqual(first.args[:3], second.args[:3])
        for header in ("X-Demo-Timestamp", "X-Demo-Signature"):
            self.assertNotEqual(first.args[3][header], second.args[3][header])
        self.assertEqual(self.row()["published_at"], self.now)
        self.assertIn("publish_success_deduped", str(self.logs.output))
        self.assertNotIn("sensitive", str(self.logs.output))

    def test_proxy_rate_limit_and_incomplete_response_retry(self):
        self.ack(429)
        self.cycle()
        self.assertEqual(self.row()["last_status"], 429)
        self.now += 61
        self.ack(201)
        self.client.getresponse.return_value.__enter__.return_value.length = 1000
        self.cycle()
        self.assertEqual(self.row()["error"], "network")
        self.now += 121
        self.ack(200)
        self.cycle()
        self.assertEqual(self.row()["published_at"], self.now)

    def test_retry_limit(self):
        self.ack(503)
        for _ in range(10):
            self.cycle()
            self.now += 3601
        self.assertEqual(self.client.request.call_count, demo.MAX_ATTEMPTS)
        self.assertIsNone(self.row()["next_attempt_at"])
        self.assertIn("publish_terminal_failure", str(self.logs.output))

    def test_terminal_status_or_mismatched_ack(self):
        for status, changes in [(code, {}) for code in (301, 400, 401, 409, 413)] + [
            (200, {"event": "f" * 40}),
            (201, {"project": "other"}),
            (200, {"deduplicated": 1}),
            (200, {"deduplicated": False}),
            (201, {"deduplicated": True}),
        ]:
            with self.subTest(status=status, changes=changes):
                self.e.db.x("DELETE FROM demo_merges")
                self.ack(status, **changes)
                self.cycle()
                row = self.row()
                self.assertEqual(row["last_status"], status)
                self.assertIsNone(row["published_at"])
                self.assertIsNone(row["next_attempt_at"])

    def test_skips_and_alerts(self):
        for changes in (
            {"merged": False},
            {"merged_at": None},
            {"draft": True},
            {"state": "open"},
            {"base": dict(self.pr["base"], ref="main")},
            {"base": dict(self.pr["base"], repo={"full_name": "other/repo"})},
            {"merge_commit_sha": None},
            {"merge_commit_sha": "0" * 40},
            {"merge_commit_sha": "abc"},
        ):
            self.e.gh.request.return_value = 200, [dict(self.pr, **changes)]
            self.cycle()
        self.connection.assert_not_called()
        self.assertEqual(self.e.db.q("SELECT * FROM demo_merges"), [])
        self.assertTrue(self.e.db.one("SELECT * FROM alerts WHERE kind='demo-sha'"))
        self.assertIn("publish_skipped_unconfigured", str(self.logs.output))

    def test_disabled_and_remapped_targets_cannot_replay(self):
        self.ack(500)
        self.cycle()
        self.now += 120
        self.mapping["enabled"] = False
        self.e.gh.reset_mock()
        self.cycle()
        self.e.gh.request.assert_not_called()
        self.mapping.update(enabled=True, base="main")
        self.cycle()
        self.client.request.assert_called_once()

    def test_no_historical_backfill_and_failed_page_recovery(self):
        self.now += 1
        self.cycle()
        self.connection.assert_not_called()
        self.now += 1000
        closed = dict(self.pr, merged_at=None, updated_at="2025-01-01T00:05:00Z")
        merged = dict(closed, merged_at=closed["updated_at"])
        self.e.gh.request.side_effect = [
            (200, [closed] * 100),
            OSError(),
            (200, [closed] * 100),
            (200, [merged]),
        ]
        self.cycle()
        self.e.db = DB(self.path)
        self.cycle()
        self.assertEqual(self.row()["published_at"], self.now)

    def test_config_refuses_bad_origins_keys_and_projects(self):
        for url in (
            "http://example.org",
            "https://user@example.org",
            "https://example.org/a",
            "https://example.org?",
            "https://example.org#x",
            "https://example.org:0",
        ):
            with self.assertRaises(ValueError):
                demo.configuration(dict(self.section, origin=url))
        self.mapping["project"] = "bad project"
        self.cycle()
        self.mapping["project"] = "demo-app"
        Path(self.section["producer_key_file"]).write_bytes(secrets.token_bytes(31))
        self.cycle()
        self.e.gh.request.assert_not_called()
        self.connection.assert_not_called()
