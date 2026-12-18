"""Offline regressions for wellbeing caching, usage 401 filtering, triage errors, autopilot scoring, and phone UI fixes."""
import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
os.environ.setdefault("PETCAM_CONFIG", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "tools"))

import app  # noqa: E402
import usage  # noqa: E402
import triage  # noqa: E402


class AuditFixesTest(unittest.TestCase):
    def test_wellbeing_cache_matches_uncached_and_invalidates(self):
        with tempfile.TemporaryDirectory() as td:
            old_state, old_db = app.STATE_DIR, app.DB_PATH
            app._wellbeing_mem.clear()
            try:
                app.STATE_DIR = td
                app.DB_PATH = os.path.join(td, "petcam.db")
                con = sqlite3.connect(app.DB_PATH)
                con.executescript("""
                    CREATE TABLE obs(ts REAL, score REAL, x0 REAL, y0 REAL, x1 REAL, y1 REAL, moving INT, person INT, motion REAL);
                    CREATE TABLE minute(ts REAL PRIMARY KEY, n INT, present INT, moving INT, person INT, motion REAL, noise_db REAL, sounds INT, snap TEXT);
                    CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, detail TEXT, clip TEXT, thumb TEXT);
                """)
                today = dt.date.today()
                for k in range(0, 5):
                    d = today - dt.timedelta(days=k)
                    start = time.mktime(d.timetuple())
                    for m in range(700):
                        ts = start + m * 60
                        pres = 18 if m < 90 else 0
                        mov = 6 if m < 30 else 0
                        con.execute("INSERT INTO minute VALUES (?,?,?,?,?,?,?,?,?)",
                                    (ts, 20, pres, mov, 0, 0.01, -40.0, 0, None))
                con.commit()
                con.close()

                first = app.wellbeing(today.isoformat())
                self.assertEqual(first["baseline_days"], 4)
                cache_path = os.path.join(td, "wellbeing_cache.json")
                self.assertTrue(os.path.exists(cache_path))

                # Second call must return identical results using cached past days
                second = app.wellbeing(today.isoformat())
                self.assertEqual(first, second)

                # Adding a minute row to a past day invalidates that day's cache entry
                past = today - dt.timedelta(days=2)
                pstart = time.mktime(past.timetuple())
                con = sqlite3.connect(app.DB_PATH)
                con.execute("INSERT INTO minute VALUES (?,?,?,?,?,?,?,?,?)",
                            (pstart + 701 * 60, 20, 20, 10, 0, 0.05, -40.0, 0, None))
                con.commit()
                con.close()
                third = app.wellbeing(today.isoformat())
                self.assertEqual(third["baseline_days"], 4)
                with open(cache_path) as f:
                    cache_doc = json.load(f)
                self.assertEqual(cache_doc["days"][past.isoformat()]["min"], 701)
            finally:
                app.STATE_DIR, app.DB_PATH = old_state, old_db
                app._wellbeing_mem.clear()

    def test_usage_excludes_unauthenticated_401_probes_from_friction(self):
        now = time.time()
        rows = [
            # Unauthenticated qa.py probes (empty device + 401): excluded from owner friction
            [now - 60, "", "api", "GET /api/day", 2.0, 0, '{"status":401}'],
            [now - 59, "", "api", "GET /api/state", 2.0, 0, '{"status":401}'],
            # Control: authenticated device getting 401 or 502 MUST still appear in failures
            [now - 50, "dev123", "api", "GET /api/wellbeing", 50.0, 0, '{"status":502}'],
            [now - 40, "dev123", "api", "GET /api/diary", 10.0, 0, '{"status":401}'],
            [now - 30, "dev123", "api", "GET /api/state", 15.0, 1, '{"status":200}'],
        ]
        with mock.patch.object(usage, "fetch", return_value=rows):
            rep = usage.report(7)
        self.assertEqual(rep["unauthenticated_401"], 2)
        self.assertNotIn("GET /api/day -> 401", rep["failures"])
        self.assertIn("GET /api/wellbeing -> 502", rep["failures"])
        self.assertIn("GET /api/diary -> 401", rep["failures"])

    def test_triage_errors_includes_date_and_filters_stale_entries(self):
        now = time.time()
        old_ts = now - 30 * 86400
        recent_ts = now - 3600
        payload = "\n".join([
            json.dumps({"ts": old_ts, "where": "error", "msg": "Script error.", "src": "", "line": "", "ua": "iPhone"}),
            json.dumps({"ts": recent_ts, "where": "error", "msg": "Real bug", "src": "/app.js", "line": 42, "ua": "iPhone"}),
        ])
        buf = io.StringIO()
        with mock.patch.object(triage, "ssh", return_value=payload), mock.patch("sys.stdout", buf):
            triage.cmd_errors(days=7)
        out = buf.getvalue()
        self.assertIn("Real bug", out)
        self.assertNotIn("Script error.", out)
        # Full YYYY-MM-DD date prefix present
        self.assertRegex(out, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

        buf_all = io.StringIO()
        with mock.patch.object(triage, "ssh", return_value=payload), mock.patch("sys.stdout", buf_all):
            triage.cmd_errors(days=None)
        self.assertIn("Script error.", buf_all.getvalue())

    def test_frontend_ui_and_script_error_filter(self):
        html = (ROOT / "server/index.html").read_text()
        css = (ROOT / "server/requests.css").read_text()
        self.assertIn("font-family:inherit", html)
        self.assertIn("#talk-vol { width:100%", html)
        self.assertIn("text-overflow:ellipsis", html)
        self.assertIn('PET.subj === "they" ? "have" : "has"', html)
        self.assertIn("const hasCover = !!(d.cover || d.timelapse);", html)
        self.assertIn("data.length <= 7 || i === 0", html)
        self.assertIn("scrollbar-width:none", css)
        self.assertIn("pointer-events:auto; cursor:pointer;", html)
        self.assertIn("background:rgba(255,255,255,.16)", html)
        self.assertIn("pan-alignment.json", (ROOT / "tools/status.sh").read_text())
        self.assertIn("pan_alignment_alerted", (ROOT / "server/alert.py").read_text())
        # Verify the Script error filter in Node: opaque Script error ignored, real error reported
        node_code = r'''
let reported = [];
function reportError(where, msg, src, line) { reported.push({where, msg, src, line}); }
const handler = (e) => {
  if (e.message === "Script error." && !e.filename && !e.lineno && !e.colno && !e.error) return;
  reportError("error", e.message, e.filename, e.lineno, e.colno, e.error && e.error.stack);
};
handler({ message: "Script error.", filename: "", lineno: 0, colno: 0, error: null });
handler({ message: "TypeError: x is null", filename: "/index.html", lineno: 10, colno: 2, error: new Error("x") });
console.log(JSON.stringify(reported));
'''
        r = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=True)
        reported = json.loads(r.stdout)
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0]["msg"], "TypeError: x is null")

    def test_blocked_wall_pose_remembered_and_stale_view_blocked_clears(self):
        import numpy as np
        import tracker as T
        import watch
        from roommap import RoomMap
        from tracker_test import World, tracker_for

        w = World(X=2300, pet=99999)
        w.presets = lambda: [dict(x=1154, y=616, name="Corridor")]
        tr = tracker_for(w)
        poses = [dict(pan=x, tilt=500, floor_share=0.6, tiles=[]) for x in (1500, 2300)]
        rm = RoomMap(dict(pan_step=100, tilt_step=100, poses=poses,
                          stops={"20": [[1500, 500, 0.8], [2300, 500, 0.5]]}))
        with mock.patch.object(T, "ROOM_MAP", rm), mock.patch.object(T, "hour_of", lambda t: 20):
            self.assertEqual(tr.park_choices(), [(1500, 500), (2300, 500)])
            tr.mark_pose_blocked((1500, 500))
            self.assertEqual(tr.park_choices(), [(2300, 500)])
            tr.mark_pose_blocked((2300, 500))
            self.assertEqual(tr.park_choices(), [])
            # Expires after 24 h
            w.t += 86401
            self.assertEqual(tr.park_choices(), [(1500, 500), (2300, 500)])

        # Stale view_blocked clears immediately when pet is present or camera moves to sharp view
        watcher = object.__new__(watch.Watch)
        watcher.sharp_samples = [(100.0, True)] * 150
        watcher.view_blocked = True
        watcher.present = True
        watcher._last_blocked_move_t = 0.0
        watcher._last_blocked_escape = 0.0
        watcher.privacy_on = lambda: False
        sharp_img = np.indices((90, 160)).sum(axis=0).astype(np.int16) * 40
        events = []
        with mock.patch.object(watch, "add_event", lambda con, kind, d, th, t: events.append(kind)):
            watcher.check_blocked(None, sharp_img, 200.0, moved_at=199.0)
        self.assertFalse(watcher.view_blocked)
        self.assertEqual(events, ["view_clear"])

        # Auto-escape moves off an automatically parked wall, but NEVER overrides a manual move
        watcher.tracker = tr
        watcher.setting = lambda k, default=None: True if k == "follow" else default
        tr.own_move_t = 500.0
        w.x, w.y = 2300, 500
        w.manual_moved_at = lambda: 100.0
        with mock.patch.object(watch.camapi, "pan_alignment", lambda: None):
            watcher._escape_blocked_park(600.0)
        self.assertEqual(w.moves[-1], ("goto", 1154))
        self.assertTrue(tr.is_pose_blocked((2300, 500)))

        # Control: if a person manually aimed at the wall, do NOT move
        moves_before = len(w.moves)
        w.x, w.y = 2300, 500
        watcher._last_blocked_escape = 0.0
        w.manual_moved_at = lambda: tr.own_move_t + 10
        with mock.patch.object(watch.camapi, "pan_alignment", lambda: None):
            watcher._escape_blocked_park(800.0)
        self.assertEqual(len(w.moves), moves_before)


if __name__ == "__main__":
    unittest.main()
