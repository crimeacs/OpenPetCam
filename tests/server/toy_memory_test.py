"""Toy memory (server/watch.py DECOYS, server/app.py _update_decoys).

The verifier can score a plush toy as the pet (1.0), and the app then reports her "resting" over the toy for an hour.
When the owner taps "Not in this picture" while a box is shown, that box is remembered as a toy: a verified box on
the same spot, at the same view, that still looks the same is ignored. If the patch changes (she lies on it), the
camera points elsewhere, the memory expires, or the owner taps her inside it, the box counts again.
  python3 tests/server/toy_memory_test.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
os.environ.setdefault("PETCAM_SITE_ENV", os.path.join(HERE, "..", "..", "config", "site.env.example"))
import watch  # noqa: E402
import app  # noqa: E402

watch.log = lambda *a: None

TOY = [0.435, 0.385, 0.538, 0.509]          # the box the app showed in report 20261120-142602
POSE = (2034, 501)


def scene(seed=0, toy_shift=0, dog=False, light=0.0):
    """640x360 room with a textured 'toy' at TOY; dog=True paints a different animal over it."""
    rng = np.random.default_rng(1)
    a = np.full((360, 640, 3), 180, np.float32) + rng.normal(0, 4, (360, 640, 3))
    x0, y0, x1, y1 = int(TOY[0] * 640), int(TOY[1] * 360), int(TOY[2] * 640), int(TOY[3] * 360)
    toy = np.random.default_rng(7).integers(40, 200, (y1 - y0, x1 - x0, 1)).astype(np.float32)
    a[y0:y1, x0 + toy_shift:x1 + toy_shift] = toy[:, :max(0, min(x1 + toy_shift, 640) - x0 - toy_shift)]
    if dog:
        yy, xx = np.mgrid[y0 - 10:y1 + 10, x0 - 20:x1 + 20]
        a[y0 - 10:y1 + 10, x0 - 20:x1 + 20] = (120 + 60 * np.sin(xx / 5.0) * np.cos(yy / 7.0))[..., None]
    a += light + np.random.default_rng(seed).normal(0, 1.0, a.shape)
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


class Ver:
    threshold = 0.8142

    def prob(self, img, box):
        return 1.0                              # the verifier is fooled by the toy, as in the report


class ToyMemoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.clock = 1_800_000_000.0
        os.makedirs(os.path.join(self.dir, "2026-11-20"))
        for p in [patch.object(watch, "DECOYS", os.path.join(self.dir, "decoys.json")),
                  patch.object(watch, "MARKS", self.dir),
                  patch.object(watch, "now", side_effect=lambda: self.clock),
                  patch.object(app, "DECOYS_FILE", os.path.join(self.dir, "decoys.json")),
                  patch.object(app, "MARKS_DIR", self.dir),
                  patch.object(app, "position", return_value=POSE),
                  patch.object(app, "aim", side_effect=AssertionError("no camera moves")),
                  patch.object(app.time, "time", side_effect=lambda: self.clock),
                  patch.dict(app._mark_last, clear=True)]:
            p.start()
            self.addCleanup(p.stop)
        self.live = {"present": True, "status": "ok", "score": 1.0, "box": TOY}
        p = patch.object(app, "read_live", side_effect=lambda: dict(self.live))
        p.start()
        self.addCleanup(p.stop)
        self.frame = scene()
        p = patch.object(app, "live_frame", side_effect=lambda: self.jpg(self.frame))
        p.start()
        self.addCleanup(p.stop)
        self.w = watch.Watch.__new__(watch.Watch)
        self.w.verifier, self.w.pose = Ver(), POSE

    @staticmethod
    def jpg(img):
        b = io.BytesIO()
        img.save(b, "JPEG", quality=90)
        return b.getvalue()

    def mark_absent(self):
        out = app.mark_pet("phone", "Owner", {"absent": True})
        self.clock += app.MARK_MIN_GAP_S
        return out

    def test_without_a_mark_the_toy_counts_as_her(self):
        self.assertEqual(self.w.pet_prob(scene(seed=3), TOY), 1.0)

    def test_not_in_this_picture_over_a_box_ignores_that_toy_afterwards(self):
        out = self.mark_absent()
        self.assertEqual(out["toy"], "added")
        self.clock += 3600
        for seed in range(3, 8):                 # an hour later, sensor noise and a little light drift
            self.assertEqual(self.w.pet_prob(scene(seed=seed, light=seed), TOY), 0.0)
        near = [TOY[0] + 0.005, TOY[1], TOY[2] + 0.005, TOY[3]]
        self.assertEqual(self.w.pet_prob(scene(seed=9), near), 0.0, "the detector's box jitters a little")

    def test_she_lying_on_the_toy_still_counts(self):
        self.mark_absent()
        self.assertEqual(self.w.pet_prob(scene(seed=4, dog=True), TOY), 1.0)

    def test_absent_mark_ends_existing_hold_and_allows_timer_search(self):
        w = self.w
        w.setting = lambda key, default: default
        w.camera_moved_near = lambda *a, **kw: False
        w.still_hold(self.clock, self.frame, {"box": TOY}, False)
        self.clock += 3
        self.assertEqual(w.still_hold(self.clock, self.frame, None, False), TOY)
        self.assertTrue(w.search_known(self.clock))
        self.mark_absent()
        self.assertEqual(w.pet_prob(self.frame, TOY), 0.0)
        self.assertIsNone(w.still_hold(self.clock, self.frame, None, False))
        self.assertIsNone(w.still_ref)
        self.assertFalse(w.search_known(self.clock))

    def test_absent_mark_leaves_an_unrelated_still_hold_intact(self):
        w = self.w
        w.setting = lambda key, default: default
        w.camera_moved_near = lambda *a, **kw: False
        other = [0.1, 0.6, 0.3, 0.8]
        w.still_hold(self.clock, self.frame, {"box": other}, False)
        self.mark_absent()
        self.assertEqual(w.still_hold(self.clock, self.frame, None, False), other)
        self.assertTrue(w.search_known(self.clock))

    def test_cached_box_stops_counting_between_detector_runs(self):
        d = self.dir
        with patch.multiple(watch, MOVED=f"{d}/moved", HEARTBEAT=f"{d}/heartbeat", LIVE=f"{d}/live.json",
                            STATE=d, SNAPS=f"{d}/snaps", ZONES=f"{d}/zones", SETTINGS=f"{d}/settings",
                            Detector=Mock(), Verifier=Mock(side_effect=OSError), privacy_flag=lambda: False,
                            db=Mock(), SOUNDFIND=None, disk_ok=lambda _: False), \
                patch.object(watch.soundfind, "SoundFind", return_value=None):
            w = watch.Watch()
            w.verifier, w.pose = Ver(), POSE
            w.last_imaging = self.clock
            w.last_house = watch.time.strftime("%Y-%m-%d")
            w.frames.latest = lambda: self.frame
            w.frames.got_jpeg = self.jpg(self.frame)
            w.det.detect.return_value = [dict(label="dog", box=TOY, score=1.)]

            def cycle():
                w.frames.got = self.clock, 0.55, "push"
                w.cycle()
                return w.live_last

            self.assertEqual(cycle()["box"], TOY)
            self.clock += 3
            self.assertEqual(cycle()["box"], TOY)
            last_seen = w.last_seen
            self.mark_absent()
            live = cycle()
            self.assertIsNone(live["box"])
            self.assertEqual(live["score"], 0)
            self.assertEqual(w.last_seen, last_seen)
            self.assertFalse(w.search_known(self.clock))
            self.assertEqual(w.det.detect.call_count, 1, "a mark must not force extra inference")

    def test_other_view_other_spot_and_expiry_still_count(self):
        self.mark_absent()
        self.w.pose = (POSE[0] + 300, POSE[1])
        self.assertEqual(self.w.pet_prob(scene(seed=4), TOY), 1.0, "another view: the spot means something else")
        self.w.pose = POSE
        self.assertEqual(self.w.pet_prob(scene(seed=4), [0.1, 0.6, 0.2, 0.75]), 1.0, "elsewhere in the picture")
        self.clock += watch.DECOY_TTL + 1
        self.assertEqual(self.w.pet_prob(scene(seed=4), TOY), 1.0, "the memory expires")

    def test_no_box_shown_means_no_toy_memory(self):
        self.live = {"present": False, "status": "ok", "score": 0.0, "box": None}
        self.assertIsNone(self.mark_absent()["toy"])
        self.assertFalse(os.path.exists(watch.DECOYS))

    def test_tapping_her_inside_the_box_forgets_it(self):
        self.mark_absent()
        cx, cy = (TOY[0] + TOY[2]) / 2 - 0.5, (TOY[1] + TOY[3]) / 2 - 0.5
        self.assertEqual(app.mark_pet("phone", "Owner", {"fx": cx, "fy": cy})["toy"], "removed")
        self.assertEqual(self.w.pet_prob(scene(seed=4), TOY), 1.0)

    def test_memory_is_capped(self):
        for _ in range(app.DECOY_MAX + 5):
            self.mark_absent()
        with open(watch.DECOYS) as f:
            self.assertEqual(len(json.load(f)), app.DECOY_MAX)

    def test_switch_off(self):
        self.mark_absent()
        with patch.object(watch, "DECOY_ENABLED", False):
            self.assertEqual(self.w.pet_prob(scene(seed=4), TOY), 1.0)


if __name__ == "__main__":
    unittest.main()
