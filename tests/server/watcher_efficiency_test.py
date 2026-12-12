"""Watcher regressions with synthetic frames, audio, clock and motor readings. No camera or models needed."""
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
os.environ.setdefault("PETCAM_CONFIG", str(ROOT / "config/site.env.example"))
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "tools")]
import qa  # noqa: E402
import scheduled_sweep as sweep  # noqa: E402
import tracker  # noqa: E402
import watch  # noqa: E402

BOX = [0.4, 0.4, 0.6, 0.6]


class AudioEfficiency(unittest.TestCase):
    def setUp(self):
        audio = watch.Audio(Mock())
        self.block = audio.BLOCK
        process = Mock(stdout=io.BytesIO(bytes(2 * (2 * self.block + 37))))
        with patch.object(watch, "privacy_flag", return_value=False), \
                patch.object(watch.subprocess, "Popen", return_value=process) as spawn:
            audio.listen()
        self.cmd = spawn.call_args.args[0]
        self.assertEqual(audio.n_blocks, 2)  # ignore the partial final block

    def test_audio_only_subscription_batches_at_the_existing_reader_boundary(self):
        self.assertEqual(self.cmd[self.cmd.index("-allowed_media_types") + 1], "audio")
        self.assertIn("-af", self.cmd)
        self.assertIn(f"asetnsamples=n={self.block}:p=0", self.cmd[self.cmd.index("-af") + 1])

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    def test_resample_before_batching_preserves_pcm_and_does_not_pad_the_tail(self):
        # Use the live command's output path, replacing only the camera input with synthetic PCM.
        output = self.cmd[self.cmd.index("-i") + 2:]
        batched = output.copy()
        if "-af" in batched:
            batched[batched.index("-af") + 1] += ",ashowinfo"
        else:
            batched[:0] = ["-af", "ashowinfo"]
        for rate in (16000, 48000):
            for channels in (1, 2):
                with self.subTest(rate=rate, channels=channels):
                    frames = (2 * self.block + 37) * (rate // 16000)
                    raw = np.random.default_rng(3).integers(-16000, 16000, (frames, channels), dtype="<i2").tobytes()
                    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-f", "s16le", "-ar", str(rate),
                           "-ac", str(channels), "-i", "-"]
                    original = subprocess.run(cmd + ["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                                              input=raw, capture_output=True, check=True, timeout=10)
                    result = subprocess.run(cmd + batched, input=raw, capture_output=True, check=True, timeout=10)
                    self.assertEqual(result.stdout, original.stdout)
                    self.assertEqual([int(n) for n in re.findall(rb"nb_samples:(\d+)", result.stderr)],
                                     [self.block, self.block, 37])


class FrameEfficiency(unittest.TestCase):
    @staticmethod
    def jpeg(mode, width=640, height=360):
        pixels = np.random.default_rng(5).integers(0, 256, (height, width, 3), dtype=np.uint8)
        buf = io.BytesIO()
        Image.fromarray(pixels).convert(mode).save(buf, "JPEG", quality=75)
        return buf.getvalue()

    def test_push_preserves_motion_pixels_and_isolates_the_latest_image(self):
        class Finished(Exception):
            pass

        class Stream(io.BytesIO):
            def readline(self):
                line = super().readline()
                if not line:
                    raise Finished
                return line

        # Include a torn JPEG between two good ones. It must never reach the detector.
        first = self.jpeg("RGB")
        last = self.jpeg("L", 321, 181)
        packets = [first, first[:len(first) // 2], last]
        stream = Stream(b"".join(b"J %d\n" % len(b) + b for b in packets))
        fs = watch.FrameSource()
        fs.desired_mode = lambda: "push"
        fs.push_fps = lambda mode: 5
        fs.push_cmd = lambda fps: []
        seen = []

        def receive(*args):
            seen.append((fs.latest(), fs.got_jpeg, fs.prev_small, fs.frame))

        fs.on_frame = receive
        with patch.object(watch, "privacy_flag", return_value=False), \
                patch.object(watch, "camera_moved_at_recently", return_value=False), \
                patch.object(watch.subprocess, "Popen", return_value=Mock(stdout=stream)), \
                patch.object(watch.threading.Thread, "start"), self.assertRaises(Finished):
            fs.run()
        self.assertEqual(len(seen), 2)
        for (latest, jpeg, small, stored), raw in zip(seen, (first, last)):
            original = Image.open(io.BytesIO(raw)).convert("RGB").resize((640, 360))
            expected = np.asarray(original)[::4, ::4].sum(axis=2, dtype=np.int16) // 3
            np.testing.assert_array_equal(small, expected)
            self.assertEqual(jpeg, raw)
            self.assertEqual(latest.tobytes(), original.tobytes())
            self.assertIsInstance(stored, Image.Image)
            latest.paste("red", (0, 0, 10, 10))
            self.assertEqual(stored.tobytes(), original.tobytes())
        with patch.object(watch, "privacy_flag", return_value=True):
            self.assertIsNone(fs.latest())

    def test_verifier_keeps_exact_float32_input_without_runtime_repacking(self):
        verifier = watch.Verifier.__new__(watch.Verifier)
        verifier.cfg, verifier.inp, verifier.sess = {"mode": "finetuned"}, "input", Mock()
        verifier.sess.run.return_value = [np.zeros(1, dtype=np.float32)]
        for mode in ("RGB", "L"):
            with self.subTest(mode=mode):
                im = Image.open(io.BytesIO(self.jpeg(mode, 157, 123)))
                self.assertEqual(verifier.prob(im, [0, 0, 1, 1]), .5)
                x = verifier.sess.run.call_args.args[1]["input"]
                rgb = im.convert("RGB").resize((224, 224), Image.BILINEAR)
                old = (np.asarray(rgb, dtype=np.float32) / 255.0 - verifier.MEAN) / verifier.STD
                self.assertEqual(x.dtype, np.float32)
                self.assertEqual(x.shape, (1, 3, 224, 224))
                self.assertEqual(x.tobytes(), old.transpose(2, 0, 1).tobytes())
                self.assertTrue(x.flags.c_contiguous)
        verifier.sess.run.reset_mock()
        self.assertEqual(verifier.prob(im, [0, 0, .01, .01]), 0.)
        verifier.sess.run.assert_not_called()


class WatcherEfficiency(unittest.TestCase):
    def test_verifier_opens_one_model_even_when_default_is_absent(self):
        for mode, expected in (("finetuned", "custom.onnx"), ("logreg", "features.onnx"),
                               ("zeroshot", "features.onnx")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                config = Path(d) / "verifier.json"
                config.write_text(json.dumps(dict(mode=mode, model="custom.onnx", feature_model="features.onnx",
                                                  threshold=.666, mean=[0], std=[1], w=[1], b=0)))
                runtime = Mock()
                runtime.InferenceSession.return_value.get_inputs.return_value = [SimpleNamespace(name="image")]
                with patch.dict(sys.modules, onnxruntime=runtime):
                    verifier = watch.Verifier(config)
                self.assertEqual([Path(call.args[0]).name for call in runtime.InferenceSession.call_args_list], [expected])
                self.assertEqual(verifier.threshold, .666)

    def test_qa_never_uses_previous_invocation_to_certify_current_watcher(self):
        snippet = qa.REMOTE[qa.REMOTE.index("inv = sh("):qa.REMOTE.index('out["journal_mb"]')]
        for invocation in ("aa" * 16, ""):
            def shell(cmd):
                if "systemctl" in cmd:
                    return invocation
                if "_SYSTEMD_INVOCATION_ID=" in cmd:
                    return ""
                return "verifier: finetuned threshold 0.9"  # the previous invocation
            data = {}
            exec(snippet, {"sh": shell, "out": data})
            self.assertEqual(bool(data["verifier"]), not invocation)

    def test_verifier_status_survives_journal_rotation_in_privacy(self):
        # Exercise the actual long-lived watch loop, not a separate one-off logger.
        w = watch.Watch.__new__(watch.Watch)
        w.privacy_on = lambda: True
        w.privacy_cycle = lambda: None
        w.verifier = SimpleNamespace(cfg={"mode": "finetuned"}, threshold=.666)
        records = []
        with patch.object(watch, "now", lambda: t), patch.object(watch, "log", lambda line: records.append((t, line))):
            for t in range(1000000, 1000000 + 40 * 3600, 60):
                w.cycle()
            self.assertTrue(any(t - when < 6 * 3600 and line == "verifier: finetuned threshold 0.666"
                                for when, line in records), records)
            self.assertLessEqual(len(records), 7)
            records.clear()
            w.verifier = None
            t += 24 * 3600
            w.cycle()
            self.assertEqual(records, [])

    def test_tracking_does_not_poll_the_motor_for_a_disabled_feature(self):
        cam = Mock()
        cam.moved_at.return_value = 0
        cam.position.return_value = (1300, 550)
        cam.frame_steps.return_value = (733, 424)
        tr = tracker.Tracker(cam, None, clock=lambda: 1000)
        with patch.object(tracker, "RETURN_AFTER_PAUSE", False):
            tr.step(BOX, moving=False, box_t=1000)
            self.assertEqual(cam.position.call_count, 0)
        with patch.object(tracker, "RETURN_AFTER_PAUSE", True):
            tr.step(BOX, moving=False, box_t=1000)
            self.assertEqual(tr.rest_anchor, (1000, 1300, 550))

    def test_cached_box_cannot_make_an_empty_patch_a_new_still_sighting(self):
        w = watch.Watch.__new__(watch.Watch)
        w.setting = lambda key, default: default
        w.camera_moved_near = lambda *a, **kw: False
        room = Image.new("RGB", (160, 90))
        pet = room.copy()
        pet.paste("white", (64, 36, 80, 54))
        w.last_detect = 1000
        w.still_hold(1000, pet, {"box": BOX}, False)
        w.still_hold(1003, pet, {"box": BOX}, False)
        self.assertEqual(w.still_ref["t"], 1000)
        w.still_hold(1006, room, {"box": BOX}, False)
        w.last_detect = 1048
        self.assertIsNone(w.still_hold(1048, room, None, False))

    def test_search_does_not_read_camera_for_a_minute_already_saved(self):
        w = watch.Watch.__new__(watch.Watch)
        w.frames = Mock()
        with patch.object(watch.os.path, "exists", return_value=True):
            w.search_snap(1000)
        w.frames.latest.assert_not_called()

    def test_manual_move_drops_old_box_and_refreshes_once_after_settling(self):
        with tempfile.TemporaryDirectory() as d, patch.multiple(
                watch, MOVED=f"{d}/moved", HEARTBEAT=f"{d}/heartbeat", LIVE=f"{d}/live.json",
                STATE=d, SNAPS=f"{d}/snaps", ZONES=f"{d}/zones", SETTINGS=f"{d}/settings",
                Detector=Mock(), Verifier=Mock(side_effect=OSError), privacy_flag=lambda: False,
                db=Mock(), SOUNDFIND=None, log=Mock(), disk_ok=lambda _: False):
            clock = [1000.]
            with patch.object(watch, "now", lambda: clock[0]), patch.object(watch.soundfind, "SoundFind", return_value=None):
                w = watch.Watch()
                w.last_imaging = clock[0]
                w.last_house = watch.time.strftime("%Y-%m-%d")
                w.frames.latest = lambda: Image.new("RGB", (160, 90))
                w.frames.got_jpeg = b"jpeg"
                w.det.detect.side_effect = [[dict(label="dog", box=BOX, score=1.)], []]
                def cycle(t):
                    clock[0] = t
                    w.frames.got = t, .55, "push"
                    w.cycle()
                    return w.live_last["box"]
                self.assertEqual(cycle(1000.), BOX)
                Path(watch.MOVED).touch()
                os.utime(watch.MOVED, (1001., 1001.))
                self.assertIsNone(cycle(1002.))
                self.assertEqual(w.det.detect.call_count, 1)
                self.assertIsNone(cycle(1004.))
                self.assertEqual(w.det.detect.call_count, 2)
                self.assertIsNone(cycle(1007.))
                self.assertEqual(w.det.detect.call_count, 2)

    def test_search_does_not_confirm_the_same_frame_twice(self):
        # The decoder can advance between checking freshness and taking the frame lock.
        w = watch.Watch.__new__(watch.Watch)
        w.privacy_on = lambda: False
        w.frames = SimpleNamespace(t=1001., lag=.5, lock=threading.Lock(), frame=object(), want=lambda: None)
        def acquire():
            w.frames.t = 1002.
            w.frames.got = (1002., .5, "push")
            return Image.new("RGB", (64, 36))
        w.frames.latest = acquire
        w.verified_box = Mock(return_value=BOX)
        clock = [1002.]
        with patch.object(watch, "now", lambda: clock[0]), \
                patch.object(watch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)), \
                patch.object(watch, "snapshot", side_effect=OSError):
            self.assertEqual(w.find_pet(1000.), BOX)
            self.assertIsNone(w.find_pet(1000., wait=.1))
        self.assertEqual(w.verified_box.call_count, 1)

    def test_stop_during_final_inference_wins_even_without_a_centring_move(self):
        cam = Mock()
        cam.moved_at.return_value = 0
        cam.position.return_value = (1300, 550)
        cam.frame_steps.return_value = (733, 424)
        clock = [1000.]
        def find(after):
            clock[0] += 1
            return BOX
        tr = tracker.Tracker(cam, find, clock=lambda: clock[0], cancelled=lambda since: clock[0] >= 1002.)
        self.assertIn("you cancelled", tr.search("you asked"))
        self.assertIsNone(tr.found)
        cam.aim.assert_not_called()
        cam.goto.assert_not_called()

    def test_frame_arriving_during_a_pause_cannot_overwrite_paused_status(self):
        w = watch.Watch.__new__(watch.Watch)
        w.live_last = {"status": "ok", "t": 1000.}
        w.privacy_on = lambda: w.live_last["status"] == "privacy"
        def pause(*_):
            w.live_last = {"status": "privacy", "t": 1002.}
        w._write_preview = pause
        with patch.object(watch, "now", lambda: 1001.), patch.object(watch, "write_json") as write:
            w.publish_tick(1001., 0.)
        write.assert_not_called()

    def test_preview_is_discarded_on_concurrent_pause(self):
        w = watch.Watch.__new__(watch.Watch)
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "preview.jpg")
            paused = [False]
            def disk_check(_):
                paused[0] = True
                return True
            with patch.object(watch, "PREVIEW", path), patch.object(watch, "disk_ok", disk_check), \
                    patch.object(watch, "privacy_flag", lambda: paused[0]):
                w._write_preview(b"frame", 1000.)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_detector_blob_matches_original_letterboxing(self):
        d = watch.Detector.__new__(watch.Detector)
        rgb = Image.fromarray(np.random.default_rng(7).integers(0, 256, (360, 640, 3), dtype=np.uint8))
        for img in (rgb, rgb.convert("L"), rgb.crop((0, 0, 91, 207))):
            for h, w in ((256, 416), (416, 416), (384, 640)):
                r = min(w / img.width, h / img.height)
                size = round(img.width * r), round(img.height * r)
                canvas = np.full((h, w, 3), 114, dtype=np.uint8)
                canvas[:size[1], :size[0]] = img.convert("RGB").resize(size, Image.BILINEAR)
                blob, scale = d._prep(img, (h, w))
                self.assertEqual(scale, r)
                self.assertTrue(blob.flags.c_contiguous)
                self.assertEqual(blob.dtype, np.float32)
                np.testing.assert_array_equal(blob, canvas[:, :, ::-1].transpose(2, 0, 1)[None])


class SweepPrivacy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.flag = Path(tmp.name) / "privacy"
        self.lock = Path(tmp.name) / "capture.lock"
        self.folder = Path(tmp.name) / "sweep"
        self.folder.mkdir()
        (self.folder / "plan.json").write_text(json.dumps({"poses": [{"pan": 900, "tilt": 450}]}))
        self.move = Mock(return_value=(900, 450))
        self.camera = Mock(return_value=SimpleNamespace(returncode=0, stdout=b"j" * 11000))
        p = patch.multiple(sweep, STATE=tmp.name, ROOT=tmp.name, LOCK=str(self.lock),
                           _motors=lambda: (300, 500), _goto=self.move, sh=self.camera, cam_host=lambda: "test")
        p.start()
        self.addCleanup(p.stop)

    def run_sweep(self, settle=lambda _: None):
        with patch.object(sweep.time, "sleep", settle):
            sweep.run("sweep")
        self.assertFalse(self.lock.exists())

    def assert_paused(self):
        self.assertFalse(list(self.folder.glob("*.jpg")))
        self.assertFalse((self.folder / "done.json").exists())
        self.assertIn("privacy", (self.folder / "failed.json").read_text())

    def test_missing_flag_allows_capture_and_return(self):
        self.run_sweep()
        self.assertTrue((self.folder / "done.json").exists())
        self.assertEqual(len(list(self.folder.glob("*.jpg"))), 1)
        self.move.assert_called_with(300, 500)

    def test_unknown_flag_stops_before_moving(self):
        self.flag.write_text("")
        self.run_sweep()
        self.move.assert_not_called()
        self.assert_paused()

    def test_pause_during_settling_prevents_picture_and_return(self):
        self.run_sweep(lambda _: self.flag.write_text("1"))
        self.camera.assert_not_called()
        self.assertEqual(self.move.call_count, 2)
        self.assert_paused()

    def test_toggle_during_snapshot_discards_picture(self):
        def capture(*args):
            self.flag.write_text("1")
            self.flag.write_text("0")
            return SimpleNamespace(returncode=0, stdout=b"j" * 11000)
        self.camera.side_effect = capture
        self.run_sweep()
        self.assert_paused()


if __name__ == "__main__":
    unittest.main()
