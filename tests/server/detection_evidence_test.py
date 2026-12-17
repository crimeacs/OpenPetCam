"""The watcher should use only evidence from this view, at the verifier's actual cutoff."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import watch  # noqa: E402


PET = [.4, .4, .6, .6]
OTHER = [.1, .1, .25, .25]


def proposal(box, score=.9):
    return dict(label="dog", box=box, score=score)


class DetectionEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        self.t = 1000.
        for p in (patch.multiple(watch, HEARTBEAT=f"{d}/heartbeat", LIVE=f"{d}/live", MOVED=f"{d}/moved",
                                 SETTINGS=f"{d}/settings", STATE=d, SNAPS=f"{d}/snaps", ZONES=f"{d}/zones",
                                 DECOYS=f"{d}/decoys", PREVIEW=f"{d}/preview", log=Mock(), SOUNDFIND=None,
                                 now=lambda: self.t, db=Mock(), disk_ok=lambda _: False, privacy_flag=lambda: False,
                                 Detector=Mock(), Verifier=Mock(side_effect=OSError)),
                  patch.object(watch.soundfind, "SoundFind", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        w = self.w = watch.Watch()
        w.last_privacy_check = self.t
        w.last_house = watch.time.strftime("%Y-%m-%d")
        w.current_pose = lambda t: None
        w.det_dynamic = False
        w.det.detect.side_effect = lambda img, **kw: [proposal(PET)] if img.getpixel((0, 0))[0] else []
        w.verifier = Mock(threshold=.8142, cfg=None)
        w.verifier.prob.return_value = .99

    def cycle(self, t, visible, age=0., mode="push"):
        self.t = t
        w = self.w
        w.last_imaging = t
        w.frames.got = t - age, watch.STREAM_LAG[mode], mode
        w.frames.got_jpeg = b"test"
        w.frames.latest = lambda: Image.new("RGB", (160, 90), "white" if visible else "black")
        w.cycle()
        return w.live_last["box"]

    def test_untrusted_counter_pauses_follow_and_find_without_losing_video_or_detection(self):
        w = self.w
        w.setting = lambda key, default: True if key == "follow" else default
        w.tracker.step = Mock(return_value=None)
        w.find_requested = Mock(side_effect=[False, True])
        w.find = Mock()
        w.pose, w.pose_t = (0, 500), 995.
        w.pan_landmarks = [(1, 2)]
        with patch.object(watch.camapi, "pan_alignment", return_value="mismatch"):
            self.assertEqual(self.cycle(1000., True), PET)
            self.assertFalse(w.last_pose_settled[1])
            self.assertFalse(w.pan_landmarks)
            self.assertEqual(self.cycle(1003., True), PET)
            w.find.assert_not_called()
            w.tracker.step.assert_not_called()
            with self.assertRaises(watch.camapi.Busy):
                watch.automatic_camera_action(w.tracker.step)
        self.assertTrue(Path(watch.HEARTBEAT).exists())

    def test_old_picture_cannot_spend_the_post_move_refresh_on_an_empty_view(self):
        # The buffered picture arrived after the turn but was captured before it.
        self.assertIsNone(self.cycle(1000., False))
        Path(watch.MOVED).touch()
        os.utime(watch.MOVED, (1001., 1001.))
        self.assertIsNone(self.cycle(1002.75, False, age=1.5))
        self.assertEqual(self.cycle(1004., True), PET)
        self.assertEqual(self.cycle(1007., True), PET)
        self.assertEqual(self.w.det.detect.call_count, 2, "one refresh, on the new picture")

    def test_old_picture_cannot_report_a_pet_in_the_new_empty_view(self):
        self.assertEqual(self.cycle(1000., True), PET)
        self.w.tracker.last_move = 1001.
        self.assertIsNone(self.cycle(1002.75, True, age=1.5))
        self.assertIsNone(self.cycle(1004., False))
        self.assertEqual(self.w.last_seen, 1000.)
        self.assertEqual(self.w.det.detect.call_count, 2)

    def test_usable_push_or_main_frame_already_counted_before_wall_clock_settle(self):
        # Follow accepts a fresh frame on the substream clock slightly
        # before the full ignore period elapses. Check even on a still view.
        for i, mode in enumerate(("push", "main")):
            t = 1000. + i * 60
            self.assertIsNone(self.cycle(t - 3., False, mode=mode))
            Path(watch.MOVED).touch()
            os.utime(watch.MOVED, (t, t))
            self.w.tracker.last_move = t
            self.assertEqual(self.cycle(t + 1.4, True, mode=mode), PET)
            self.assertEqual(self.cycle(t + 3., True, mode=mode), PET)
            self.assertEqual(self.w.det.detect.call_count, 2 * (i + 1), mode)

    def test_manual_move_during_inference_retires_that_result(self):
        def moved(img, **kw):
            Path(watch.MOVED).touch()
            os.utime(watch.MOVED, (1000.1, 1000.1))
            return [proposal(PET)]
        self.w.det.detect.side_effect = moved
        self.assertIsNone(self.cycle(1000., True))
        self.assertFalse(self.w.present)
        self.assertIsNone(getattr(self.w, "native_anchor", None))
        self.w.det.detect.side_effect = lambda *a, **kw: []
        self.assertIsNone(self.cycle(1003., False))
        self.assertEqual(self.w.det.detect.call_count, 2)

    def test_follow_with_no_capture_yet_after_privacy(self):
        w = self.w
        w.privacy_cycle()
        w.resume_after_privacy()
        w.tracker.last_move = 1000.
        w.tracker.step = Mock(return_value=None)
        w.frames.motion_c = (999., .2, .2)
        w.frames.motion_track.estimate = Mock(return_value=(.2, .2, 2, .3, 999., .1, .1))
        w.setting = lambda k, default: True if k == "follow" else default
        self.assertIsNone(self.cycle(1001., True, age=.6))
        w.det.detect.assert_not_called()
        w.tracker.step.assert_called_once()
        self.assertIsNone(w.tracker.step.call_args.args[0])
        self.assertIsNone(w.tracker.step.call_args.kwargs["motion"])
        self.assertIsNone(w.tracker.step.call_args.kwargs["fast"])

    def test_just_accepted_probability_is_not_rounded_down(self):
        self.w.verifier.prob.return_value = self.w.verifier.threshold
        self.assertEqual(self.cycle(1000., True), PET)

    def test_just_rejected_probability_is_not_rounded_up(self):
        self.w.verifier.threshold = .8
        self.w.verifier.prob.return_value = .7999
        self.assertIsNone(self.cycle(1000., True))
        self.assertIsNone(getattr(self.w, "native_anchor", None))

    def test_the_best_verifier_score_wins_even_if_the_display_scores_tie(self):
        self.w.det.detect.side_effect = lambda *a, **kw: [proposal(OTHER), proposal(PET, .3)]
        self.w.verifier.prob.side_effect = [.9811, .9814]
        self.assertEqual(self.cycle(1000., True), PET)
        self.assertEqual(self.w.native_anchor["box"], PET)

    def test_unrelated_boxes_do_not_crowd_the_pet_out_of_a_native_recheck(self):
        w = self.w
        w.det_dynamic = True
        self.assertEqual(self.cycle(1000., True), PET)
        toys = [proposal([x, .7, x + .1, .9]) for x in (.1, .4, .7)]
        w.det.detect.side_effect = lambda img, **kw: toys + [proposal(PET, .2)] if kw.get("shape") else []
        self.assertEqual(self.cycle(1030., True), PET)
        self.assertEqual(w.verifier.prob.call_count, 2)
        self.assertEqual(w.native_anchor["t"], 1000., "a native recheck cannot extend its own evidence")

    def test_corrected_toy_cannot_anchor_a_wider_native_box(self):
        w = self.w
        w.det_dynamic = True
        self.assertEqual(self.cycle(1000., True), PET)
        # A box over the same toy is wide enough to miss the stricter toy IoU.
        wide = [.34, .34, .66, .66]
        self.assertLess(watch.iou(PET, wide), watch.DECOY_IOU)
        self.assertGreater(watch.iou(PET, wide), watch.NATIVE_ROUTINE_IOU)
        w.is_decoy = lambda img, box: box == PET
        w.det.detect.side_effect = lambda img, **kw: [proposal(wide if kw.get("shape") else PET)]
        self.assertIsNone(self.cycle(1030., True))
        self.assertIsNone(w.native_anchor)
        self.assertEqual(w.det.detect.call_count, 2)

    def test_a_privacy_gap_invalidates_the_native_recheck(self):
        w = self.w
        w.det_dynamic = True
        self.assertEqual(self.cycle(1000., True), PET)
        w.privacy_cycle()
        w.det.detect.side_effect = lambda img, **kw: [proposal(PET)] if kw.get("shape") else []
        self.assertIsNone(self.cycle(1010., False))
        self.assertEqual(w.det.detect.call_count, 2)


if __name__ == "__main__":
    unittest.main()
