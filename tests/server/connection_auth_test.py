"""Opening Live must not wait for a metadata write on the shared camera database."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import app  # noqa: E402


class ConnectionAuthTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(app, "DB_PATH", str(Path(root) / "test.db")))
        app.init_auth_db()
        value = app.new_device("Phone", "old", "Browser")
        self.cookie = f"{app.DEVICE_COOKIE}={value}"
        self.device = value.split(".")[0]
        self.writer = app.dbc()
        self.addCleanup(self.writer.close)

    def test_busy_writer_does_not_hold_up_live_and_metadata_retries(self):
        def last_ip():
            return self.writer.execute("SELECT last_ip FROM devices WHERE id=?", (self.device,)).fetchone()[0]

        now = time.time()
        self.writer.execute("BEGIN IMMEDIATE")
        with patch.object(app.time, "time", return_value=now):
            started = time.monotonic()
            self.assertEqual(app.device_from_cookie(self.cookie, "new")["id"], self.device)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertIsNone(app.device_from_cookie(self.cookie + "x"))
        self.writer.rollback()
        self.assertEqual(last_ip(), "old")
        # A burst of requests for the page, preview and video should share one attempt.
        with patch.object(app.time, "time", return_value=now + 1):
            self.assertTrue(app.device_from_cookie(self.cookie, "new"))
            self.assertEqual(last_ip(), "old")
        with patch.object(app.time, "time", return_value=now + app.DEV_CACHE_TTL + 1):
            self.assertTrue(app.device_from_cookie(self.cookie, "new"))
            self.assertEqual(last_ip(), "new")
        app.revoke_device(self.device)
        self.writer.execute("BEGIN IMMEDIATE")
        self.assertIsNone(app.device_from_cookie(self.cookie))

    def test_revocation_during_auth_cannot_repopulate_the_cache(self):
        # Revoke on another connection immediately after reading a valid row.
        compare = app.hmac.compare_digest

        def revoke_while_checking(stored, supplied):
            app.revoke_device(self.device)
            return compare(stored, supplied)

        with patch.object(app.hmac, "compare_digest", side_effect=revoke_while_checking):
            self.assertIsNone(app.device_from_cookie(self.cookie))
        self.assertIsNone(app.device_from_cookie(self.cookie))

    def test_required_database_errors_still_propagate(self):
        self.writer.execute("DROP TABLE devices")
        with self.assertRaises(sqlite3.OperationalError):
            app.device_from_cookie(self.cookie)


if __name__ == "__main__":
    unittest.main()
