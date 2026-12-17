"""A distant return to an endpoint picture can expose accumulated pan drift."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import watch  # noqa: E402


class PanDriftTest(unittest.TestCase):
    edge, interior = (3700, 400), (1400, 400)

    def setUp(self):
        self.w = w = watch.Watch.__new__(watch.Watch)
        w.tracker = watch.Tracker(Mock(), None, clock=lambda: 0)
        w.search_rec = None
        w.privacy_on = lambda: False
        w.view_issue = None
        rng = np.random.default_rng(93)
        self.landmark, self.room, self.other = [
            np.asarray(Image.fromarray(a).resize((160, 90)))
            for a in rng.integers(0, 255, (3, 24, 36), dtype=np.uint8)
        ]
        self.enterContext(patch.dict(watch.camapi._params, v={"steps_pan": 3700, "steps_tilt": 1000}))
        self.state = self.enterContext(patch.object(watch.camapi, "pan_alignment", return_value=None))
        self.flag = self.enterContext(patch.object(watch.camapi, "flag_pan_mismatch"))
        self.read = self.enterContext(patch.object(watch.camapi, "cam_get"))
        self.motor = self.enterContext(patch.object(watch.camapi, "motor_cmd"))
        self.enterContext(patch.object(watch, "add_event"))

    def tearDown(self):
        self.read.assert_not_called()
        self.motor.assert_not_called()
        self.w.tracker.cam.goto.assert_not_called()

    def search(self, t, pos, gray, settled=True):
        self.w.tracker.last_move = t - 3
        self.w.tracker.cam.position.return_value = pos
        with patch.object(watch, "now", return_value=t):
            self.w.record_search_frame(Image.fromarray(gray), [], None, settled)

    def park(self, t, pos, gray, settled=True, occupied=False):
        self.w.frame_capture_t = t
        self.w.last_pose_settled = (t, settled, pos)
        self.w.check_alignment(None, t, gray, t - 3, occupied)

    def visits(self, *, since=100, old=None, settled=True):
        self.search(since, self.edge, self.landmark, settled)
        self.search(500, self.interior, self.room if old is None else old)
        self.search(530, self.edge, self.landmark)
        self.search(550, (1900, 700), self.other)
        self.flag.assert_not_called()

    def test_settled_park_after_search(self):
        self.visits()
        self.park(560, self.interior, self.landmark, settled=False)
        self.flag.assert_not_called()
        self.park(570, self.interior, self.landmark)
        self.flag.assert_called_once_with()
        self.assertFalse(self.w.pan_landmarks)

    def test_vertical_shift_must_agree_with_tilt(self):
        rng = np.random.default_rng(2)
        self.landmark = np.asarray(Image.fromarray(rng.integers(0, 255, (2, 32), dtype=np.uint8)).resize((160, 90)))
        shifted = np.pad(self.landmark, ((10, 0), (0, 0)), mode="edge")[:90]
        for dy in (-48, 48):
            self.w.pan_landmarks = None
            self.interior = (1400, 400 + dy)
            self.visits()
            self.park(570, self.interior, shifted)
            self.assertEqual(self.flag.call_count, int(dy > 0))

    def test_search_stop_after_manual_visits(self):
        self.park(10, self.edge, self.landmark)
        self.park(50, self.interior, self.room)
        self.park(450, self.edge, self.landmark)
        self.park(460, (1800, 700), self.other)
        self.w.tracker.searching = True
        self.w.tracker.park_views = {}
        self.flag.side_effect = lambda: setattr(self.state, "return_value", "mismatch")
        self.search(480, self.interior, self.landmark)
        self.flag.assert_called_once_with()
        self.assertIsNone(self.w.search_rec["frames"][-1]["pos"])
        self.assertFalse(self.w.tracker.park_views[self.interior])

    def test_untrusted_counter_is_not_used_as_a_cached_pose(self):
        self.state.return_value = "mismatch"
        self.w.pose, self.w.pose_t = self.interior, 100.
        with patch.object(watch.camapi, "motor_status") as read:
            self.assertIsNone(self.w.current_pose(101))
            self.assertIsNone(self.w.current_pose(150))
            self.assertIsNone(self.w.pose)
            read.assert_not_called()

    def test_single_or_unsettled_or_stale_endpoint_is_inconclusive(self):
        for kwargs in ({"since": 400}, {"settled": False}, {"since": -1500}):
            with self.subTest(kwargs=kwargs):
                self.w.pan_landmarks = None
                self.visits(**kwargs)
                self.park(570, self.interior, self.landmark)
                self.flag.assert_not_called()

    def test_interior_must_have_previously_looked_different(self):
        self.visits(old=self.landmark)
        self.park(570, self.interior, self.landmark)
        self.flag.assert_not_called()

    def test_near_full_turn_is_inconclusive(self):
        self.interior = (300, 400)
        self.visits()
        self.park(570, self.interior, self.landmark)
        self.flag.assert_not_called()

    def test_same_stop_is_not_two_visits(self):
        self.park(10, self.interior, self.room)
        self.park(100, self.edge, self.landmark)
        self.park(500, self.edge, self.landmark)
        self.park(530, (1900, 700), self.other)
        self.park(560, self.interior, self.landmark)
        self.flag.assert_not_called()

    def test_occupied_and_paused_frames_are_excluded(self):
        self.visits()
        self.park(570, self.interior, self.landmark, occupied=True)
        self.w.privacy_on = lambda: True
        self.park(640, self.interior, self.landmark)
        self.assertFalse(self.w.pan_landmarks)
        self.flag.assert_not_called()

    def test_blank_quadrant_is_inconclusive(self):
        self.landmark = self.landmark.copy()
        self.landmark[:55, :90] = 70
        self.visits()
        self.park(570, self.interior, self.landmark)
        self.flag.assert_not_called()

    def test_interlock_forgets_old_landmarks(self):
        self.visits()
        self.state.return_value = "verify"
        self.park(570, self.interior, self.landmark)
        self.assertFalse(self.w.pan_landmarks)
        self.state.return_value = None
        self.park(580, (1900, 700), self.other)
        self.park(590, self.interior, self.landmark)
        self.flag.assert_not_called()

    def test_no_motor_poll_when_cache_is_empty(self):
        self.visits()
        watch.camapi._params["v"] = None
        self.park(570, self.interior, self.landmark)
        self.flag.assert_not_called()


if __name__ == "__main__":
    unittest.main()
