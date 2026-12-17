"""A search should leave a usable likely view, without losing control of the camera."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import tracker as T  # noqa: E402
import watch  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402
from roommap import RoomMap  # noqa: E402


def room():
    poses = [dict(pan=x, tilt=500, floor_share=0.0 if x == 1200 else .6, tiles=[])
             for x in [600, 1200, 1800, 2300, 2800]]
    return RoomMap(dict(pan_step=100, tilt_step=100, poses=poses,
                        stops={"4": [[1200, 500, .8], [1800, 500, .6], [600, 500, .2]],
                               "5": [[2800, 500, .7], [600, 500, .1]]}))


class ParkTest(unittest.TestCase):
    def setUp(self):
        w = self.w = World(X=2300, pet=99999)
        w.presets = lambda: [dict(x=2300, y=500, name="Default")]
        self.tr = tracker_for(w)
        self.tr.sweep_plan = lambda y: [(2900, 500)]
        self.hour = 4
        for p in (patch.object(T, "ROOM_MAP", room()), patch.object(T, "hour_of", lambda t: self.hour)):
            p.start()
            self.addCleanup(p.stop)

    def test_hourly_view_beats_default_and_floorless_stop(self):
        msg = self.tr.search("test")
        self.assertEqual(self.w.position(), (1800, 500))
        self.assertIn("not found", msg)
        self.assertIn("heatmap", msg)
        self.assertEqual(self.tr.own_move_t, self.w.t)
        self.assertFalse(self.tr.last_search_found)

    def test_uses_hour_at_finish_and_no_map_fallback(self):
        def plan(y):
            self.hour = 5
            return []
        self.tr.sweep_plan = plan
        self.tr.search("test")
        self.assertEqual(self.w.position(), (2800, 500))
        self.tr.sweep_plan = lambda y: []
        self.hour = 6
        self.assertIn("saved view", self.tr.search("test"))
        self.assertEqual(self.w.position(), (2300, 500))

    def test_reject_wall_or_slip_for_this_search_only(self):
        def observe(after):
            if self.w.position()[0] == 1800:
                self.tr.note_park_view(self.w.position(), blocked=True)
            return self.w.find_pet(after)
        self.tr.find_pet = observe
        self.tr.search("test")
        self.assertEqual(self.w.position(), (600, 500))
        self.tr.find_pet = self.w.find_pet
        self.tr.search("test")
        self.assertEqual(self.w.position(), (1800, 500))

    def test_one_alternate_after_verified_bad_landing(self):
        self.tr.find_pet = self.observer(self.tr)
        self.tr.park_blocked = Mock(return_value=True)
        msg = self.tr.search("test")
        self.assertEqual(self.w.moves[-2:], [("goto", 1800), ("goto", 600)])
        self.tr.park_blocked.assert_called_once()
        self.assertIn("blocked", msg)
        self.assertEqual(self.tr.own_move_t, self.w.t)

    def observer(self, tr):
        def observe(after):
            tr.note_park_view(self.w.position(), blocked=False)
            return self.w.find_pet(after)
        return observe

    def test_no_blind_second_move(self):
        self.tr.park_blocked = Mock(return_value=True)
        self.tr.search("test")
        self.tr.park_blocked.assert_not_called()
        self.assertEqual(self.w.position(), (1800, 500))

    def test_cannot_park_at_invalid_or_known_blocked_view(self):
        T.ROOM_MAP.stops_by_hour[4] = [(1800, 500, float("nan")), (600, 500, 0),
                                      (1200, 500, .3), (2000, 500, .2), (2800, 995, .1)]
        self.assertEqual(self.tr.park_choices(), [])
        self.tr.searching = True
        self.tr.note_park_view(self.w.position(), blocked=True)
        self.assertIn("stayed", self.tr._park(self.w.position(), "test"))
        self.assertEqual(self.w.moves, [])

    def test_never_correct_after_takeover_or_pan_slip(self):
        for kind in ("manual", "cancel", "slip"):
            with self.subTest(kind=kind):
                tr = tracker_for(self.w)
                tr.find_pet = self.observer(tr)
                tr.sweep_plan = lambda y: [(2900, 500)]
                def check(pose, settled):
                    if kind == "manual":
                        self.w.manual_moved_at = lambda: self.w.t
                    elif kind == "cancel":
                        tr.cancelled = lambda since: True
                    else:
                        tr.note_slip()
                    return True
                tr.park_blocked = check
                msg = tr.search("test")
                self.assertEqual(self.w.position(), (1800, 500))
                if kind != "slip":
                    self.assertIn("stopped", msg)
                self.w.manual_moved_at = lambda: -1e9

    def test_no_sighting_overridden(self):
        self.w.pet = 1800
        self.tr.park_blocked = Mock(return_value=True)
        self.assertIn("found her", self.tr.search("test"))
        self.tr.park_blocked.assert_not_called()


class ParkVisionTest(unittest.TestCase):
    def setUp(self):
        self.w = w = watch.Watch.__new__(watch.Watch)
        self.clock = 100.
        w.tracker = tracker_for(World())
        w.tracker.searching = True
        w.tracker.search_t0 = 95.
        w.tracker.search_reason = "test"
        w.tracker.cam.position = lambda: (1800, 500)
        w.privacy_on = lambda: False
        w.det = Mock()
        w.det.detect.return_value = []
        w.frames = Mock()
        w.search_rec = None
        w.search_tick = lambda: None
        w.governor_ok = lambda: True
        self.wall = Image.new("L", (160, 90), 90)
        self.open = Image.fromarray(np.random.default_rng(2).integers(0, 256, (90, 160), np.uint8))
        self.picture = self.wall
        def latest():
            w.frames.got = (self.clock, .5, "sub")
            return self.picture
        w.frames.latest = latest
        def sleep(s):
            self.clock += s
        for p in (patch.object(watch, "now", lambda: self.clock), patch.object(watch.time, "sleep", sleep)):
            p.start()
            self.addCleanup(p.stop)

    def test_only_fresh_unoccupied_blocked_frames_can_prompt_an_alternate(self):
        self.assertTrue(self.w.park_blocked((1800, 500), 100.))
        self.assertGreater(self.clock, 101.)
        self.w.det.detect.return_value = [{"label": "person", "score": .7}]
        self.assertFalse(self.w.park_blocked((1800, 500), self.clock))
        self.picture = self.open
        self.w.det.detect.return_value = []
        self.assertFalse(self.w.park_blocked((1800, 500), self.clock))
        self.w.privacy_on = lambda: True
        self.picture = self.wall
        self.assertFalse(self.w.park_blocked((1800, 500), self.clock))

    def test_repeated_frame_and_timeouts_are_inconclusive(self):
        self.w.frames.latest = lambda: self.wall
        self.w.frames.got = (101., .5, "sub")
        self.assertFalse(self.w.park_blocked((1800, 500), self.clock))
        self.assertLess(self.clock, 106.)

    def test_failed_motion_check_cannot_authorize_more_motion(self):
        self.w.record_search_frame = Mock(return_value=None)
        self.assertFalse(self.w.park_blocked((1800, 500), self.clock))

    def test_settled_stop_marks_obstruction_even_without_private_data(self):
        self.w.record_search_frame(self.wall, [], None, True)
        self.assertIs(self.w.tracker.park_views.get((1800, 500)), False)

    def test_general_reference_is_optional_and_separate_from_presets(self):
        def cells(img):
            return np.asarray(img)[10:].reshape(8, 10, 16, 10).mean((1, 3)).round().tolist()
        other = Image.fromarray(np.random.default_rng(3).integers(0, 256, (90, 160), np.uint8))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "grids.json"
            path.write_text(json.dumps(dict(version=1, clear=[cells(self.open)], limited=[cells(other)])))
            self.assertIsNone(watch.load_view_reference(path))
            self.w.park_reference = watch.load_view_reference(path, general=True)
            self.assertTrue(self.w.blocked_stop(other, (1800, 500)))
            self.assertFalse(self.w.blocked_stop(self.open, (1800, 500)))


if __name__ == "__main__":
    unittest.main()
