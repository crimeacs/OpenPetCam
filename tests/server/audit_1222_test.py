"""Regressions found in the 2026-12-22 audit: view alert flapping, forgotten blocked parks, silent pan holds,
the Wellbeing page rescanning two weeks of observations, and housekeeping losing a race with the prune loop."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "tests/server")]
import alert  # noqa: E402
import app  # noqa: E402
import tracker as T  # noqa: E402
import watch  # noqa: E402
from roommap import RoomMap  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402


class BlockedView(unittest.TestCase):
    def watcher(self):
        w = object.__new__(watch.Watch)
        w.sharp_samples, w.view_blocked, w.present = [], False, False
        w._last_blocked_escape = 0.0
        w.privacy_on = lambda: False
        w._escape_blocked_park = lambda t: None
        return w

    def feed(self, w, values, t=0.0):
        events = []
        with mock.patch.object(watch, "add_event", lambda con, kind, d, th, ts: events.append((ts, kind))), \
                mock.patch.object(watch, "view_sharpness", side_effect=values):
            for _ in values:
                w.check_blocked(None, None, t)
                t += watch.PERIOD
        return events, t

    def test_view_hovering_at_the_limit_does_not_flap(self):
        # Recorded 12-22: a wall whose sharpness wanders just across BLOCKED_SHARPNESS gave 75 event pairs in 2 h.
        values = ([20.0] * 40 + [62.0] * 4) * 55
        events, _ = self.feed(self.watcher(), values)
        self.assertEqual([k for _, k in events], ["view_blocked"])

    def test_clear_view_ends_the_warning_at_once_and_needs_new_evidence_to_return(self):
        w = self.watcher()
        _, t = self.feed(w, [20.0] * 200)
        self.assertTrue(w.view_blocked)
        events, t = self.feed(w, [300.0] * 3, t)
        self.assertEqual([k for _, k in events], ["view_clear"])
        events, _ = self.feed(w, [20.0] * 100, t)      # 5 min of blur is not yet "blocked for 10 minutes"
        self.assertEqual(events, [])

    def test_escape_leaves_the_warning_until_the_new_view_is_seen_clear(self):
        w = self.watcher()
        del w._escape_blocked_park
        world = World(X=2300, pet=99999)
        world.presets = lambda: [dict(x=1154, y=616, name="Corridor")]
        world.manual_moved_at = lambda: 0.0
        w.tracker = tracker_for(world)
        w.tracker.own_move_t = 500.0
        w.setting = lambda k, d=None: True
        w.view_blocked = True
        with mock.patch.object(watch.camapi, "pan_alignment", lambda: None):
            w._escape_blocked_park(5000.0)
        self.assertEqual(world.moves[-1], ("goto", 1154))
        events, _ = self.feed(w, [300.0] * 3, 5003.0)
        self.assertEqual([k for _, k in events], ["view_clear"], "every view_blocked needs its view_clear")


class BlockedPark(unittest.TestCase):
    def setUp(self):
        self.world = World(X=2300, pet=99999)
        self.world.presets = lambda: [dict(x=1154, y=616, name="Corridor")]
        self.tr = tracker_for(self.world)
        poses = [dict(pan=x, tilt=500, floor_share=0.6, tiles=[]) for x in (1500, 2300)]
        rm = RoomMap(dict(pan_step=100, tilt_step=100, poses=poses, stops={"20": [[1500, 500, 0.8], [2300, 500, 0.5]]}))
        for p in (mock.patch.object(T, "ROOM_MAP", rm), mock.patch.object(T, "hour_of", lambda t: 20)):
            p.start()
            self.addCleanup(p.stop)

    def test_a_search_does_not_forget_a_blocked_park(self):
        self.tr.mark_pose_blocked((1500, 500))
        result = self.tr.search("test")
        self.assertIn("(2300, 500)", result, "parked back at the wall it was told about")

    def test_reported_position_a_few_steps_off_is_the_same_view(self):
        self.tr.mark_pose_blocked((1503, 498))
        self.assertTrue(self.tr.is_pose_blocked((1500, 500)))
        self.assertFalse(self.tr.is_pose_blocked((1700, 500)))

    def test_saved_view_known_to_be_blocked_is_not_the_fallback(self):
        for pose in ((1500, 500), (2300, 500), (1154, 616)):
            self.tr.mark_pose_blocked(pose)
        self.tr.park_views = {}
        self.assertNotIn("Corridor", self.tr._park((800, 500), "test"))


class Alerts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state, self.sent, self.rows = {"seen_events": []}, [], []
        self.clock = time.mktime((2030, 1, 7, 8, 20, 0, 0, 0, -1))
        self.hold = Path(tmp.name) / "pan-alignment.json"
        con = types.SimpleNamespace(execute=lambda *a: types.SimpleNamespace(fetchall=lambda: list(self.rows)), close=lambda: None)
        real_local = time.localtime
        for p in (mock.patch.multiple(alert, STATE=tmp.name, REPORTS=tmp.name + "/reports", load_state=lambda: self.state,
                                      save_state=lambda st: setattr(self, "state", copy.deepcopy(st)), age=lambda p: None,
                                      check_capture_health=lambda st: False, daily_summary=lambda st: None, db=lambda: con,
                                      send=lambda title, *a, **k: self.sent.append((title, self.clock))),
                  mock.patch.dict(sys.modules, {"scheduled_sweep": types.SimpleNamespace(check=lambda: [])}),
                  mock.patch.object(time, "time", lambda: self.clock),
                  mock.patch.object(time, "localtime", lambda s=None: real_local(self.clock if s is None else s))):
            p.start()
            self.addCleanup(p.stop)

    def run_hours(self, h):
        for _ in range(int(h * 12)):
            alert.check()
            self.clock += 300
        return [s for s in self.sent if "alignment" in s[0]]

    def test_long_hold_is_repeated_by_day_and_bounded(self):
        self.hold.write_text(json.dumps({"state": "mismatch", "t": self.clock}))
        self.assertEqual(len(self.run_hours(3)), 1)
        self.assertGreaterEqual(len(self.run_hours(9)), 2, "a 12 h hold was announced only once")
        got = self.run_hours(72)
        self.assertLessEqual(len(got), 4)
        self.assertTrue(all(8 <= time.localtime(t).tm_hour < 22 for _, t in got))
        self.hold.unlink()
        self.assertEqual(len(self.run_hours(24)), len(got))

    def test_repeated_view_warnings_push_once_an_hour(self):
        alert.check()                                        # the first run consumes silently
        for i in range(20):
            for kind in ("view_blocked", "view_clear"):
                self.rows.append({"id": len(self.rows), "ts": self.clock, "kind": kind, "detail": "{}"})
                self.clock += 30
            alert.check()
        self.assertEqual(len(self.sent), 2, self.sent)


class Wellbeing(unittest.TestCase):
    def test_a_new_day_reads_only_the_days_that_are_not_cached(self):
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/petcam.db"
            with mock.patch.multiple(watch, DB=path):
                watch.init_db()
            con = sqlite3.connect(path)
            _, noon, _ = app.day_bounds("2030-01-20")
            first = int(noon - 17 * 86400)
            con.executemany("INSERT INTO minute VALUES(?,?,?,?,?,?,?,?,?)",
                            ((t, 1, 1, 0, 0, 0, None, 0, None) for t in range(first, int(noon + 2 * 86400), 600)))
            con.executemany("INSERT INTO obs VALUES(?,?,?,?,?,?,?)",
                            ((t + 1, 1, 0, None, 0, 1, 0) for t in range(first, int(noon + 2 * 86400), 600)))
            con.commit()
            con.close()
            ranges = []
            real = app.dbc

            class Spy:
                def __init__(self):
                    self.con = real()

                def execute(self, q, a=()):
                    if "FROM obs" in q:
                        ranges.append(a[1] - a[0])
                    return self.con.execute(q, a)

                def close(self):
                    self.con.close()

            with mock.patch.multiple(app, DB_PATH=path, STATE_DIR=d, dbc=Spy), \
                    mock.patch.dict(app._wellbeing_mem, clear=True), \
                    mock.patch.object(time, "time", lambda: noon + 12 * 3600):
                app.wellbeing("2030-01-20")
                ranges.clear()
                with mock.patch.object(time, "time", lambda: noon + 36 * 3600):
                    result = app.wellbeing("2030-01-21")
            self.assertEqual(result["baseline_days"], 0)
            self.assertLessEqual(sum(ranges), 3 * 86400, "the first look of a day rescanned the whole baseline")


class Housekeeping(unittest.TestCase):
    def test_a_clip_removed_by_the_prune_loop_does_not_stop_it(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(3):
                Path(d, f"{i}.mp4").write_bytes(b"x" * 10)
            real = os.path.getmtime

            def racing(p):
                if str(p).endswith("1.mp4") and os.path.exists(p):
                    os.remove(p)
                return real(p)

            with mock.patch.object(watch, "CLIPS", d), mock.patch.object(os.path, "getmtime", racing):
                watch.prune_clips_by_size(1)

    def test_day_counts_use_a_small_index(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(watch, "DB", f"{d}/petcam.db"):
            watch.init_db()
            con = sqlite3.connect(watch.DB)
            plan = str(con.execute("EXPLAIN QUERY PLAN SELECT date(ts,'unixepoch','localtime') d, count(*) "
                                   "FROM minute GROUP BY d").fetchall())
            con.close()
        self.assertIn("COVERING INDEX", plan)


if __name__ == "__main__":
    unittest.main()
