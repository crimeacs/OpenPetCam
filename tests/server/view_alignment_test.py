"""A settled motor counter is not proof the lens turned. Synthetic frames, no hardware."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import watch  # noqa: E402


class AlignmentTest(unittest.TestCase):
    def setUp(self):
        self.w = w = watch.Watch.__new__(watch.Watch)
        w.tracker = watch.Tracker(None, None, clock=lambda: 0)
        w.privacy_on = lambda: False
        w.view_issue = None
        self.events = []
        rng = np.random.default_rng(22)
        self.room, self.wall = rng.integers(0, 256, (2, 90, 160), dtype=np.uint8)
        self.pose = (1600, 500)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "reference.json"
        def event(con, kind, *args, **kwargs):
            self.events.append(kind)
        for p in [patch.object(watch, "MOVED", str(Path(d.name) / "moved")),
                  patch.object(watch, "add_event", event),
                  patch.object(watch.camapi, "motor_cmd", side_effect=AssertionError("never move"))]:
            p.start()
            self.addCleanup(p.stop)

    def observe(self, t, pose, gray, moved, settled=True, occupied=False):
        self.w.last_pose_settled = (t, settled, pose)
        self.w.frame_capture_t = t - 0.5
        self.w.check_alignment(None, t, gray, moved, occupied)
        return self.w.view_issue

    def test_busy_position_is_not_cached_as_settled(self):
        with patch.object(watch.camapi, "motor_status", side_effect=[("1", 1250, 500), ("0", *self.pose)]) as reads:
            self.assertIsNone(self.w.current_pose(100))
            self.assertIsNone(self.w.current_pose(100.1))
            self.assertEqual(self.w.current_pose(104), self.pose)
            self.assertEqual(reads.call_count, 2)

    def test_manual_pan_must_change_the_picture(self):
        self.assertIsNone(self.observe(10, self.pose, self.room, 1))
        self.assertEqual(self.observe(22, (800, 500), self.room, 16), "pan")
        self.assertEqual(self.observe(25, (800, 500), self.room, 16), "pan")
        self.assertEqual(self.events, ["pan_slip"])
        self.assertIsNone(self.observe(32, (400, 500), self.wall, 28))
        self.assertEqual(self.events, ["pan_slip"])

    def test_final_park_uses_the_last_search_frame(self):
        rec = {}
        with patch.object(watch, "now", return_value=90):
            self.w.check_pan_slip(rec, Image.fromarray(self.wall), [3200, 500])
        self.assertEqual(self.observe(106, self.pose, self.wall, 100), "pan")
        self.assertEqual(self.events, ["pan_slip"])

    def test_stale_scenes_tilt_only_and_unsettled_frames_are_not_slips(self):
        self.observe(10, self.pose, self.room, 1)
        self.assertIsNone(self.observe(15, (1000, 500), self.room, 13, False))
        self.assertIsNone(self.observe(22, (1600, 420), self.room, 17))
        self.assertIsNone(self.observe(122, (900, 420), self.room, 116))
        self.assertFalse(self.events)

    def reference(self):
        def cells(g):
            return g[10:].reshape(8, 10, 16, 10).mean((1, 3)).round().tolist()
        self.path.write_text(json.dumps(dict(version=1, pose=self.pose, clear=[cells(self.room)],
                                             limited=[cells(self.wall)])))
        self.w.view_reference = watch.load_view_reference(self.path)

    def test_known_bad_view_requires_two_distinct_clear_samples_at_the_saved_pose(self):
        self.reference()
        self.assertIsNone(self.observe(10, self.pose, self.wall, 1))
        self.assertIsNone(self.observe(10, self.pose, self.wall, 1))
        self.assertIsNone(self.observe(14, self.pose, self.wall, 1, occupied=True))
        self.assertIsNone(self.observe(18, self.pose, self.wall, 1))
        self.assertEqual(self.observe(22, self.pose, self.wall, 1), "limited")
        self.assertEqual(self.observe(26, self.pose, self.wall, 1), "limited")
        self.assertIsNone(self.observe(32, self.pose, self.room, 1))
        self.assertIsNone(self.observe(40, (1600, 700), self.wall, 34))
        self.assertIsNone(self.observe(44, (1600, 700), self.wall, 34))
        self.assertEqual(self.events, ["view_mismatch"])

    def test_bad_reference_or_flat_frame_cannot_claim_a_mismatch(self):
        self.assertIsNone(watch.load_view_reference(self.path))
        self.path.write_text('{"version":1,"pose":[1,2],"clear":[],"limited":[[null]]}')
        self.assertIsNone(watch.load_view_reference(self.path))
        self.reference()
        for t in (10, 14):
            self.assertIsNone(self.observe(t, self.pose, np.zeros_like(self.room), 1))
        self.assertFalse(self.events)

    def test_untrusted_view_cannot_train_sound_location(self):
        self.w.last_pose_settled = (100, True, self.pose)
        self.w.view_issue = "pan"
        self.w.last_detect = 100
        self.w.sound_gate_t = 100
        self.w.note_sound_view(100, {"box": [0, 0, 1, 1]}, 0.)
        self.assertFalse(getattr(self.w, "sound_views", []))


if __name__ == "__main__":
    unittest.main()
