"""The live trace should read only two hours, and telemetry should commit once per batch."""
import json
from contextlib import contextmanager
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import app  # noqa: E402


class AppBatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = patch.object(app, "DB_PATH", str(Path(temp.name) / "data.db"))
        db.start()
        self.addCleanup(db.stop)
        app.init_auth_db()
        self.con = app.dbc()
        self.addCleanup(self.con.close)

    def test_trace_covers_midnight_without_fetching_the_entire_day(self):
        self.con.executescript("""
            CREATE TABLE minute(ts INTEGER PRIMARY KEY, n INT, present INT, moving INT);
            CREATE TABLE obs(ts REAL, score REAL, moving INT);
        """)
        midnight = int(app.day_bounds("2026-01-03")[1])
        now = midnight + 123
        start = midnight - 11 * 600
        self.con.executemany("INSERT INTO minute VALUES(?,?,?,?)", [
            (start - 60, 1, 1, 1), (start, 2, 1, 1), (start + 60, 1, 0, 0),
            (midnight, 1, 1, 1), (midnight + 60, 1, 1, 0),
        ])
        self.con.execute("INSERT INTO obs VALUES(?,0,0)", (midnight + 2,))
        server = app.AppServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/api/trace"
        with patch.object(app, "usage"), patch.object(app.time, "time", return_value=now), \
             patch.object(app, "activity_rows", wraps=app.activity_rows) as read:
            with self.assertRaises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(url)
            self.assertEqual(exc.exception.code, 401)
            with patch.object(app.Handler, "authed", return_value=True):
                with urllib.request.urlopen(url) as response:
                    bins = json.load(response)["buckets"]
        self.assertEqual(len(bins), 12)
        self.assertEqual(bins[0], {"n": 2, "present": 0.25, "moving": 0.25})
        self.assertEqual(bins[11], {"n": 2, "present": 0.5, "moving": 0.0})
        self.assertTrue(all(b["n"] == 0 for b in bins[1:-1]))
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[1:], (start, midnight + 600))
        ui = (ROOT / "server/index.html").read_text()
        section = ui[ui.index("async function refreshTrace"):ui.index("setInterval(refreshTrace")]
        self.assertIn("/api/trace", section)
        self.assertNotIn("/api/day", section)

    def test_usage_writes_and_retention_commit_together(self):
        class OneBatch(queue.Queue):
            def get(self, block=True, timeout=None):
                if block and self.empty():
                    raise StopIteration
                return super().get(block, timeout)

        rows = OneBatch()
        stamp = time.time()
        for i in range(20):
            rows.put((stamp, "", "api", "state", i, 1, None))
        self.con.execute("INSERT INTO usage VALUES(1,'','ui','expired',0,1,NULL)")
        sql = []
        con = app.dbc()
        con.set_trace_callback(sql.append)
        with patch.object(app, "_usage_q", rows), patch.object(app, "dbc", return_value=con), \
             patch.object(app.time, "sleep"):
            with self.assertRaises(StopIteration):
                app._usage_writer()
        self.assertEqual(self.con.execute("SELECT count(*), sum(ms) FROM usage").fetchone()[:], (20, 190))
        self.assertEqual(sql.count("COMMIT"), 1)
        self.assertEqual(sum(stmt.startswith("BEGIN") for stmt in sql), 1)

    def test_diary_shows_true_moment_count_even_in_existing_cache(self):
        self.con.executescript("""
            CREATE TABLE minute(ts INTEGER PRIMARY KEY, n INT, present INT, moving INT, person INT, sounds INT, snap TEXT);
            CREATE TABLE obs(ts REAL, score REAL, moving INT);
        """)
        day, start, _ = app.day_bounds("2020-02-05")
        self.con.execute("INSERT INTO minute VALUES(?,1,1,1,0,0,NULL)", (start,))
        self.con.executemany("INSERT INTO events(ts,kind) VALUES(?,'active')", [(start + i,) for i in range(205)])
        with patch.object(app, "STATE_DIR", str(Path(app.DB_PATH).parent)), patch.object(app, "_diary_mem", {}):
            first = dict(app.diary()[0])
            app._load_diary_cache()[day]["row"]["events"] = 200
            second = app.diary()[0]
        self.assertEqual([first["events"], second["events"]], [205, 205])

    def test_preview_cannot_cross_a_privacy_change(self):
        state = Path(app.DB_PATH).parent
        preview = state / "preview.jpg"
        intent = state / "privacy"
        preview.write_bytes(b"picture")
        request = app.Handler.__new__(app.Handler)
        request.path = "/api/preview.jpg"
        request.authed = lambda: True
        request.send = request.send_json = lambda code, *a: code

        @contextmanager
        def pause_during_read(path, *args, **kwargs):
            with open(path, *args, **kwargs) as stream:
                if Path(path) == preview:
                    intent.write_text("1")
                yield stream

        with patch.object(app, "STATE_DIR", str(state)):
            with patch.object(app, "open", pause_during_read, create=True):
                self.assertEqual(request.do_GET(), 409)
            intent.write_text("0")
            t = time.time() - 2
            os.utime(preview, (t, t))
            self.assertEqual(request.do_GET(), 404)
            preview.write_bytes(b"new picture")
            self.assertEqual(request.do_GET(), 200)


if __name__ == "__main__":
    unittest.main()
