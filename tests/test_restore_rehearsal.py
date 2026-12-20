"""Offline restore of synthetic controller state. No service, credentials or worker access."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cipool import cli, live
from cipool.db import DB
from test_cipool import add_machine, add_repo


def snapshot(source, target):
    # The private directory and new destination are part of the restore procedure.
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(target)) as dest:
        source.backup(dest)
        if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise AssertionError("snapshot failed integrity check")


class RestoreRehearsal(unittest.TestCase):
    def test_saved_live_approval(self):
        self.rehearse(pending=False)

    def test_parked_retry(self):
        self.rehearse(pending=True)

    def rehearse(self, *, pending):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, backup, restored = (root / name for name in ("source", "backup", "restored"))
            repo = "example-owner/sample"
            with closing(DB(str(source))) as db, closing(sqlite3.connect(source)) as writer:
                add_repo(db, repo, prio=7)
                add_machine(db, "sample-worker", slots=1)
                live.save(db, True, "fixture-approval", [repo])
                if pending:
                    live.save(db, False, "dry:fixture")
                    db.put(live.PENDING, json.dumps({"saved": "fixture-approval", "parked": "dry:fixture"}))
                    self.assertEqual(live.pending_approval(db), "fixture-approval")
                # Keep the writer open so the last committed policy change can still be in WAL.
                writer.execute("UPDATE repos SET priority=9")
                writer.commit()
                snapshot(writer, backup)
                writer.execute("UPDATE repos SET priority=1")
                writer.commit()

            with closing(sqlite3.connect(backup)) as saved:
                snapshot(saved, restored)
                self.assertEqual(restored.stat().st_mode & 0o777, 0o600)
                self.assertEqual(saved.execute("SELECT priority FROM repos").fetchone(), (9,))
                cli.main(["--db", str(restored), "mode", "dry"])
                # Dry the working copy only. The recovery point must remain unchanged.
                self.assertEqual(dict(saved.execute("SELECT key,value FROM settings"))["apply"],
                                 "0" if pending else "1")

            with closing(DB(str(restored))) as db, patch.object(live, "enable") as enable:
                self.assertFalse(db.is_live())
                self.assertIsNone(db.get(live.PENDING))
                self.assertTrue(db.get(live.INTENT).startswith("dry:"))
                self.assertEqual(live.approved_repositories(db, [repo]), set())
                self.assertIsNone(live.startup(SimpleNamespace(db=db)))
                enable.assert_not_called()
                self.assertEqual(db.one("SELECT priority FROM repos WHERE full_name=?", (repo,)), {"priority": 9})
                self.assertEqual(db.one("SELECT slots FROM machines"), {"slots": 1})
