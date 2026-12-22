"""Regression tests for CPU-steal governor, watcher/search gating, tracker cooldown, alert backoff, and clip errors.

  PETCAM_SITE_ENV=config/site.env.example python3 tests/server/morning_steal_cpu_test.py
"""
import builtins
import collections
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(HERE))

import alert  # noqa: E402
import clipmedia  # noqa: E402
import petconf  # noqa: E402
import tracker as T  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402
import watch  # noqa: E402


BOX = [0.4, 0.4, 0.6, 0.6]


class Frames:
    """Fresh frame every time one is taken (matches tile_budget_test)."""

    def __init__(self, world):
        self.world, self.lock, self.frame, self.lag, self.n = world, __import__("threading").Lock(), object(), 0.0, 0

    @property
    def t(self):
        return self.world.t + 1 + self.n

    def latest(self):
        self.n += 1
        return Image.new("RGB", (64, 36))

    def want(self, *a):
        pass


class MorningStealCpuTest(unittest.TestCase):
    def test_steal_governor_resamples_immediately_at_cooldown_expiry(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as stat:
            stat_path = stat.name
        self.addCleanup(lambda: os.path.exists(stat_path) and os.unlink(stat_path))
        clock = [1000.0]
        cpu = {"total": 0, "steal": 0}
        logs = []

        def write_stat():
            with open(stat_path, "w") as f:
                f.write(f"cpu  {cpu['total'] - cpu['steal']} 0 0 0 0 0 0 {cpu['steal']} 0 0\n")

        def step(dt, steal_share):
            clock[0] += dt
            cpu["total"] += 1000
            cpu["steal"] += int(1000 * steal_share)
            write_stat()
            return g.ok()

        write_stat()
        with patch.object(watch, "now", lambda: clock[0]), patch.object(watch, "log", lambda *a: logs.append(" ".join(map(str, a)))):
            g = watch.StealGovernor(stat_path)
            for _ in range(12):
                self.assertTrue(step(10, 0.0))
            for _ in range(7):
                ok = step(10, 0.30)
            self.assertFalse(ok)
            off_until = g.off_until
            # Keep ticking with high steal until 5 s before cooldown expiry.
            while clock[0] + 10 <= off_until - 15:
                self.assertFalse(step(10, 0.30))
            dt_before = (off_until - 5) - clock[0]
            self.assertGreaterEqual(dt_before, 10)
            self.assertFalse(step(dt_before, 0.30))
            self.assertEqual(g.at, off_until - 5)

            # Now cooldown expires just 6 s (< 10 s) after the last sample while steal is still 30%.
            self.assertFalse(step(6, 0.30), "expired cooldown < 10 s after sample returned spurious True under sustained steal")
            self.assertGreater(g.off_until, off_until)

            # Next cooldown ends with 0% steal: resamples once at expiry, returns True, then obeys 10 s rate limit.
            off_until_2 = g.off_until
            while clock[0] + 10 <= off_until_2 - 15:
                self.assertFalse(step(10, 0.0))
            self.assertFalse(step((off_until_2 - 5) - clock[0], 0.0))
            samples = [0]
            orig_sample = g.sample
            g.sample = lambda: (samples.__setitem__(0, samples[0] + 1), orig_sample())[1]
            self.assertTrue(step(6, 0.0))
            self.assertEqual(samples[0], 1)
            clock[0] += 1.0
            self.assertTrue(g.ok())
            self.assertEqual(samples[0], 1, "healthy governor must still respect 10 s /proc/stat sampling interval")

    def test_native_recheck_skipped_mid_pan_and_under_steal(self):
        class Det:
            def __init__(self):
                self.calls = []

            def detect(self, img, min_score=0.1, shape=None):
                self.calls.append(shape)
                if shape == watch.NATIVE_SHAPE:
                    return [{"label": "dog", "score": 0.35, "box": BOX}]
                return []

        def make_watch(gov_ok):
            w = watch.Watch.__new__(watch.Watch)
            w.privacy_on = lambda: False
            w.det = Det()
            w.det_dynamic = True
            w.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.95)
            w.is_decoy = lambda *a: False
            w.tracker = types.SimpleNamespace(searching=True, last_move=900.0, search_t0=900.0)
            w.last_seen = 995.0
            w.record_search_frame = lambda *a: None
            w.tiled_box = lambda *a, **k: None
            w.frames = watch.FrameSource()
            w.frames.governor = types.SimpleNamespace(ok=lambda: gov_ok)
            w.frames.frame = np.zeros((360, 640, 3), dtype=np.uint8)
            w.frames.t = 1001.0
            w.frames.mode = "push"
            w.frames.lag = 0.55
            w.frames.want = lambda *a: None
            return w

        with patch.object(watch, "now", lambda: 1001.0), patch.object(watch, "privacy_flag", lambda: False), \
                patch.object(watch, "log", lambda *a: None):
            # 1. Mid-pan (find_pet_now -> panning=True) skips 384x640 even when governor is healthy.
            w_pan = make_watch(gov_ok=True)
            self.assertIsNone(w_pan.find_pet_now(1000.0))
            self.assertEqual(w_pan.det.calls, [None], "mid-pan find_pet_now must skip NATIVE_RECHECK")

            # 2. Throttled (governor_ok() == False) settled check skips 384x640.
            w_steal = make_watch(gov_ok=False)
            self.assertFalse(w_steal.governor_ok())
            self.assertIsNone(w_steal.verified_box(Image.new("RGB", (64, 36)), settled=True, look=1001.0))
            self.assertEqual(w_steal.det.calls, [None], "throttled verified_box must skip NATIVE_RECHECK")

            # 3. Settled unthrottled check (panning=False, governor_ok() == True) still runs 384x640.
            w_ok = make_watch(gov_ok=True)
            self.assertTrue(w_ok.governor_ok())
            box = w_ok.verified_box(Image.new("RGB", (64, 36)), settled=True, look=1001.0)
            self.assertIsNotNone(box)
            self.assertEqual(w_ok.det.calls, [None, watch.NATIVE_SHAPE])

    def test_throttled_search_tile_budget_and_max_s(self):
        def run_looks(gov_ok, looks=3, tile_ms=5000, search_t0_offset=-30.0):
            world = World()
            world.t = 1000.0
            clk = [0.0]
            tiled, max_s_seen = [], []
            with patch.object(watch, "now", lambda: world.t), \
                    patch.object(watch, "tile_clock", lambda: clk[0]), \
                    patch.object(watch, "log", lambda *a: None):
                w = watch.Watch.__new__(watch.Watch)
                w.frames = Frames(world)
                w.governor = types.SimpleNamespace(ok=lambda: gov_ok)
                w.privacy_on = lambda: False
                w.record_search_frame = lambda *a, **k: None
                w.det = types.SimpleNamespace(detect=lambda img, **k: [])
                w.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.95)
                frame_no = lambda: w.frames.n - 1

                def tiled_box(img, thr, judged, **k):
                    tiled.append(frame_no())
                    max_s_seen.append(k.get("max_s"))
                    clk[0] += tile_ms / 1000.0
                    return None

                w.tiled_box = tiled_box
                tr = T.Tracker(world, w.find_pet, lambda: world.t, log=lambda m: None, sleep=world.sleep)
                w.tracker = tr
                tr.searching = True
                tr.search_t0 = world.t + search_t0_offset
                tr.last_move = world.t - 5.0
                for _ in range(looks):
                    world.t += 1.0
                    tr.look(frames=T.LOOK_FRAMES)
                # Start a second search on the same Watch instance
                world.t += 100.0
                tr.search_t0 = world.t - 20.0
                tr.last_move = world.t - 5.0
                world.t += 1.0
                tr.look(frames=T.LOOK_FRAMES)
            return tiled, max_s_seen

        # Throttled: first slow empty tile pass caps max_s <= 4.0 and stops tiling for later stops of same search.
        tiled_steal, max_s_steal = run_looks(gov_ok=False)
        self.assertEqual(tiled_steal, [0, 9], f"throttled search tiled stops beyond first slow empty pass: {tiled_steal}")
        self.assertTrue(all(m == min(watch.TILE_PASS_MAX_S, 4.0) for m in max_s_steal), max_s_steal)

        # Unthrottled: every stop still gets its first tile pass and full TILE_PASS_MAX_S.
        tiled_ok, max_s_ok = run_looks(gov_ok=True)
        self.assertEqual(tiled_ok, [0, 3, 6, 9], tiled_ok)
        self.assertTrue(all(m == watch.TILE_PASS_MAX_S for m in max_s_ok), max_s_ok)

    def test_detect_intervals_and_native_look_scale_under_steal(self):
        self.assertGreaterEqual(watch.DETECT_STILL, 24)
        with tempfile.TemporaryDirectory() as d:
            world = World()
            world.t = 10000.0
            det_times = []

            def run_seq(gov_ok, lively, motion_at=None, steps=52):
                det_times.clear()
                world.t = 10000.0
                con = types.SimpleNamespace(execute=lambda *a: None, close=lambda: None)
                w = watch.Watch.__new__(watch.Watch)
                w.tracker = T.Tracker(world, world.find_pet, lambda: world.t, log=lambda m: None, sleep=world.sleep)
                w.present = lively
                w.last_seen = world.t if lively else 0.0
                w.present_since = world.t if lively else None
                w.gone_since = None if lively else world.t - 1000.0
                w.rest_since, w.moving_since = None, (world.t if lively else None)
                w.cam_moves, w.move_box0 = collections.deque(maxlen=20), None
                w.dog_sound_pending, w.activity_sound_pending = False, 0.0
                w.source, w.frame_mode = "stream", "push"
                w.offline, w.last_motion_t, w.last_detect = False, world.t if lively else 0.0, 0.0
                w.prev_small, w.prev_box, w.verifier = None, None, None
                w.last_found, w.policy_arm, w.ppo, w.code_version = [], "base", None, "test"
                w.last_imaging, w.last_house = world.t, "2099-01-01"
                w.minute, w.acc, w.last_candidate_save = None, None, 0.0
                w.audio = types.SimpleNamespace(take_minute=lambda: (None, 0), last_ok=world.t)
                w.view_blocked, w.imaging, w.find_result, w.last_bark = False, None, None, None
                w.pub_lock = __import__("threading").Lock()
                w.clips = types.SimpleNamespace(want=lambda *a: None)
                w.governor = types.SimpleNamespace(ok=lambda: gov_ok)

                def detect(img, **k):
                    det_times.append(world.t)
                    return [{"label": "dog", "score": 0.9, "box": BOX}] if lively else []

                w.det = types.SimpleNamespace(detect=detect)
                base_arr = np.full((90, 160, 3), 50, dtype=np.uint8)
                bright_arr = np.full((90, 160, 3), 120, dtype=np.uint8)

                def latest():
                    arr = bright_arr if motion_at is not None and abs(world.t - motion_at) < 0.1 else base_arr
                    return Image.fromarray(arr)

                w.frames = types.SimpleNamespace(
                    latest=latest, got_jpeg=b"j", got=(world.t, 0.55, "push"),
                    motion_c=None, motion_track=types.SimpleNamespace(anchor=lambda *a: None, estimate=lambda *a: None),
                    want=lambda *a: None, want_fast=lambda *a: None, fast=lambda: False, mode="push", lag=0.55,
                )
                w.check_frozen = lambda *a: False
                w.check_blocked = lambda *a, **k: None
                w.camera_moved_recently = lambda: False
                w.privacy_on = lambda: False
                w.setting = lambda k, default=None: False if k == "follow" else default
                w.find_requested = lambda *a: False
                w.apply_policy = lambda *a: None
                w.current_pose = lambda *a: (1850, 500)
                for m in ("save_candidate", "save_search_evidence", "check_zones", "drain_events",
                          "accumulate", "publish", "record_pose_observation", "note_sound_view", "look_after_privacy",
                          "_write_preview"):
                    setattr(w, m, lambda *a, **k: None)
                with patch.object(watch, "now", lambda: world.t), patch.object(watch, "db", lambda: con), \
                        patch.object(watch, "add_event", lambda *a: None), patch.object(watch, "log", lambda *a: None), \
                        patch.object(watch, "HEARTBEAT", os.path.join(d, "hb")), \
                        patch.object(watch, "MOVED", os.path.join(d, "moved")):
                    for _ in range(steps):
                        w.cycle()
                        world.t += 1.0
                return list(det_times)

            still_steal = run_seq(gov_ok=False, lively=False, steps=55)
            # First run at 10000 (prev is None), next must wait 2*DETECT_STILL (48 s).
            self.assertEqual(still_steal, [10000.0, 10048.0], still_steal)
            lively_steal = run_seq(gov_ok=False, lively=True, steps=20)
            self.assertEqual(lively_steal, [10000.0, 10016.0], lively_steal)
            motion_steal = run_seq(gov_ok=False, lively=False, motion_at=10005.0, steps=10)
            self.assertIn(10005.0, motion_steal, "real motion > MOTION_DETECT must still trigger immediate detection under steal")

            # native_look rate limits at 3 * NATIVE_ROUTINE_EVERY under steal.
            wn = watch.Watch.__new__(watch.Watch)
            calls = []
            wn.det = types.SimpleNamespace(detect=lambda img, shape=None, **k: calls.append(shape) or [])
            wn.det_dynamic = True
            wn.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.95)
            wn.tracker = types.SimpleNamespace(last_move=-1e9)
            wn.pose = (1200, 500)
            wn.camera_moved_near = lambda *a, **k: False
            wn.governor = types.SimpleNamespace(ok=lambda: False)
            wn.last_found = [{"label": "dog", "score": 0.6, "box": BOX, "verified": 0.95}]
            with patch.object(watch, "SETTINGS", os.path.join(d, "missing_settings.json")), \
                    patch.object(watch, "log", lambda *a: None):
                wn.native_look(None, 0.0)
                wn.last_found = []
                wn.native_look(None, 10.0)
                wn.native_look(None, 10.0 + watch.NATIVE_ROUTINE_EVERY)
                wn.native_look(None, 10.0 + 3 * watch.NATIVE_ROUTINE_EVERY)
            self.assertEqual(len(calls), 2, f"expected 3x NATIVE_ROUTINE_EVERY scaling under steal, got {calls}")

    def test_tracker_search_stamps_last_search_on_completion(self):
        w = World(X=1200, pet=99999)
        w.t = 1000.0

        def slow_find(after):
            w.advance(15.0)
            return None

        w.find_pet = slow_find
        tr = tracker_for(w)
        tr.last_search = 0.0
        res = tr.step(None, moving=False, sound=True)
        self.assertIn("not found", res)
        end_t = w.t
        self.assertGreater(end_t - 1000.0, T.SOUND_SEARCH_EVERY)
        self.assertEqual(tr.last_search, end_t, "last_search must be stamped on completion in finally:")

        w.advance(3.0)
        chained = tr.step(None, moving=False, sound=True)
        self.assertIsNone(chained, f"queued dog sound chained another search 3 s after completion: {chained}")

    def test_alert_vapid_sub_403_backoff_before_import_and_skip_systemctl(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "petcam.db")
            state_path = os.path.join(d, "alert_state.json")
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE push_subs(endpoint TEXT PRIMARY KEY, device_id TEXT, sub TEXT, prefs TEXT, created REAL)")
            ep1 = "https://web.push.apple.com/token1"
            ep2 = "https://fcm.googleapis.com/token2"
            con.execute("INSERT INTO push_subs VALUES(?,?,?,?,?)",
                        (ep1, "dev1", json.dumps({"endpoint": ep1}), json.dumps({"camera": True}), 100.0))
            con.commit()
            con.close()

            claims_seen = []

            class FakeWebPushException(Exception):
                def __init__(self, msg, code):
                    super().__init__(msg)
                    self.response = types.SimpleNamespace(status_code=code)

            def make_pywebpush(handler):
                mod = types.ModuleType("pywebpush")
                mod.WebPushException = FakeWebPushException
                mod.webpush = handler
                return mod

            with patch.object(alert, "DB", db_path), patch.object(alert, "ALERT_STATE", state_path), \
                    patch.object(alert, "log", lambda *a: None), patch.object(petconf, "PUBLIC_HOST", "petcam.example.test"):
                # Reset CONTACT to initial value if module was imported with example site.env
                def ok_webpush(sub, payload, vapid_private_key=None, vapid_claims=None, **kw):
                    claims_seen.append(dict(vapid_claims))

                with patch.dict(sys.modules, {"pywebpush": make_pywebpush(ok_webpush)}):
                    self.assertEqual(alert.send("Hi", "Body", kind="camera"), 1)
                self.assertEqual(claims_seen[-1]["sub"], "https://petcam.example.test")

                with patch.object(petconf, "PUBLIC_HOST", "localhost"):
                    with patch.dict(sys.modules, {"pywebpush": make_pywebpush(ok_webpush)}):
                        self.assertEqual(alert.send("Hi", "Body", kind="camera"), 1)
                    self.assertEqual(claims_seen[-1]["sub"], "mailto:petcam@localhost")

                # 403 BadJwtToken records per-endpoint backoff and skips importing pywebpush on subsequent runs.
                def bad_403(*a, **kw):
                    raise FakeWebPushException("403 BadJwtToken", 403)

                now_t = [5000.0]
                with patch.object(alert.time, "time", lambda: now_t[0]):
                    with patch.dict(sys.modules, {"pywebpush": make_pywebpush(bad_403)}):
                        self.assertEqual(alert.send("Down", "Body", kind="camera"), 0)
                    state = json.loads(Path(state_path).read_text())
                    self.assertIn(ep1, state.get("push_backoff", {}))
                    self.assertGreater(state["push_backoff"][ep1]["until"], now_t[0])

                    # Subsequent run within backoff: pywebpush must NOT be imported at all.
                    orig_import = builtins.__import__
                    pywebpush_imports = []

                    def spy_import(name, *a, **kw):
                        if name == "pywebpush" or name.startswith("pywebpush."):
                            pywebpush_imports.append(name)
                            return make_pywebpush(bad_403)
                        return orig_import(name, *a, **kw)

                    saved_mod = sys.modules.pop("pywebpush", None)
                    try:
                        with patch.object(builtins, "__import__", side_effect=spy_import):
                            now_t[0] += 180.0
                            self.assertEqual(alert.send("Down", "Body", kind="camera"), 0)
                    finally:
                        if saved_mod is not None:
                            sys.modules["pywebpush"] = saved_mod
                    self.assertEqual(pywebpush_imports, [], "backed-off endpoints must filter before importing pywebpush")

                    # 401 on another endpoint also backs off.
                    con = sqlite3.connect(db_path)
                    con.execute("INSERT INTO push_subs VALUES(?,?,?,?,?)",
                                (ep2, "dev2", json.dumps({"endpoint": ep2}), json.dumps({"camera": True}), 100.0))
                    con.commit()
                    con.close()

                    def bad_401(*a, **kw):
                        raise FakeWebPushException("401 Unauthorized", 401)

                    with patch.dict(sys.modules, {"pywebpush": make_pywebpush(bad_401)}):
                        self.assertEqual(alert.send("Down", "Body", kind="camera"), 0)
                    state = json.loads(Path(state_path).read_text())
                    self.assertIn(ep2, state.get("push_backoff", {}))

            # check_capture_health skips systemctl when newest_recording_age() is fresh.
            sub_calls = []
            with patch.object(alert, "privacy_requested", lambda: False), \
                    patch.object(alert, "age", lambda p: 5.0), \
                    patch.object(alert, "newest_recording_age", lambda: 5.0), \
                    patch.object(alert, "send", lambda *a, **k: 0), \
                    patch.object(alert.subprocess, "run", lambda *a, **k: (sub_calls.append(a), types.SimpleNamespace(returncode=0))[1]):
                st = {}
                alert.check_capture_health(st)
                self.assertEqual(sub_calls, [], "fresh recording must skip systemctl is-active mediamtx")
                self.assertNotIn("video", st.get("incidents", {}))

            with patch.object(alert, "privacy_requested", lambda: False), \
                    patch.object(alert, "age", lambda p: 5.0), \
                    patch.object(alert, "newest_recording_age", lambda: alert.RECORDING_STALE + 30), \
                    patch.object(alert, "send", lambda *a, **k: 0), \
                    patch.object(alert.subprocess, "run", lambda *a, **k: (sub_calls.append(a), types.SimpleNamespace(returncode=0))[1]):
                st = {}
                alert.check_capture_health(st)
                self.assertEqual(len(sub_calls), 1)
                self.assertIn("video", st.get("incidents", {}))

    def test_partial_clip_unmasked_and_bytes_freed_before_probe(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            clips = root / "clips"
            db_path = root / "test.db"
            freed = []

            class TrackedBytes(bytes):
                def __del__(self):
                    freed.append(len(self))

            def info(duration=10):
                return {"streams": [{"codec_type": "video", "codec_name": "h264", "duration": str(duration), "start_time": "0"}],
                        "format": {"duration": str(duration), "start_time": "0"},
                        "video_timeline": {"usable_packets": 10, "unique_pts": 10, "invalid_packets": 0,
                                           "first_pts_s": 0., "last_end_s": duration,
                                           "covered_duration_s": duration, "largest_gap_s": 0.}}

            probe_freed_counts = []

            def fake_probe(path):
                probe_freed_counts.append(len(freed))
                return info(10)

            Usage = collections.namedtuple("Usage", "total used free")
            with patch.object(watch, "CLIPS", str(clips)), patch.object(watch, "DB", str(db_path)), \
                    patch.object(watch, "DISK", clipmedia.FreeSpace(str(root), usage=lambda _: Usage(1e12, 0, 1e12))), \
                    patch.object(clipmedia, "probe", side_effect=fake_probe), \
                    patch.object(clipmedia.time, "sleep"):
                watch.init_db()
                con = watch.db()
                con.execute("INSERT INTO events(id,ts,kind) VALUES(1,1000,'barking')")
                con.close()
                attempt_n = [0]

                class Resp:
                    def __init__(self, data):
                        self._data = data

                    def read(self, *ra):
                        d = self._data
                        self._data = None
                        return d

                    def __enter__(self):
                        return self

                    def __exit__(self, *ea):
                        return False

                def make_resp(*a, **kw):
                    attempt_n[0] += 1
                    payload = TrackedBytes((b"a" + bytes([65 + attempt_n[0]])) * 10000)
                    return Resp(payload)

                with patch.object(watch.urllib.request, "urlopen", side_effect=make_resp):
                    with self.assertRaisesRegex(RuntimeError, "partial clip"):
                        watch.Clips().cut(1, 992)
                self.assertEqual(probe_freed_counts, [1, 2, 3],
                                 f"raw data bytes must be freed before ffprobe runs: {probe_freed_counts}")

                # Identical retry bytes (lean digest-in-seen path) also free raw data bytes immediately.
                freed_dup = []

                class TrackedDup(bytes):
                    def __del__(self):
                        freed_dup.append(len(self))

                probe_dup = []
                with patch.object(clipmedia, "probe", side_effect=lambda p: (probe_dup.append(len(freed_dup)), info(10))[1]):
                    res = clipmedia.collect_recording(
                        lambda: TrackedDup(b"z" * 20000),
                        root / "dup.source.mp4",
                        30,
                        root / "dup.capture.json",
                        keep="complete",
                    )
                self.assertEqual(probe_dup, [1])
                self.assertEqual(len(freed_dup), 3, f"duplicate attempt bytes were not freed: {freed_dup}")
                self.assertTrue(res["media_removed"])
                self.assertEqual(res["observed_video_duration_s"], 10)

                # Completely unavailable recording (no observed_video_duration_s) still reports unavailable.
                with patch.object(watch.urllib.request, "urlopen", side_effect=OSError("down")):
                    with self.assertRaisesRegex(RuntimeError, "recording unavailable"):
                        watch.Clips().cut(1, 992)

    def test_alert_check_preserves_push_backoff_across_state_save(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "petcam.db")
            state_path = os.path.join(d, "alert_state.json")
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE push_subs(endpoint TEXT PRIMARY KEY, device_id TEXT, sub TEXT, prefs TEXT, created REAL)")
            con.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT, clip TEXT, thumb TEXT, label TEXT, labelled_by TEXT)")
            ep = "https://web.push.apple.com/token_check"
            con.execute("INSERT INTO push_subs VALUES(?,?,?,?,?)",
                        (ep, "dev1", json.dumps({"endpoint": ep}), json.dumps({"camera": True}), 100.0))
            con.commit()
            con.close()

            class FakeWebPushException(Exception):
                def __init__(self, msg, code):
                    super().__init__(msg)
                    self.response = types.SimpleNamespace(status_code=code)

            mod = types.ModuleType("pywebpush")
            mod.WebPushException = FakeWebPushException
            mod.webpush = lambda *a, **kw: (_ for _ in ()).throw(FakeWebPushException("403 BadJwtToken", 403))

            with patch.object(alert, "DB", db_path), patch.object(alert, "ALERT_STATE", state_path), \
                    patch.object(alert, "STATE", d), patch.object(alert, "REPORTS", os.path.join(d, "reports")), \
                    patch.object(alert, "PRIVACY", os.path.join(d, "privacy")), \
                    patch.object(alert, "log", lambda *a: None), \
                    patch.object(alert, "privacy_requested", lambda: False), \
                    patch.object(alert, "age", lambda p: 999.0 if p == alert.HEARTBEAT else None), \
                    patch.object(alert, "newest_recording_age", lambda: 5.0), \
                    patch.object(alert, "daily_summary", lambda st: None), \
                    patch.dict(sys.modules, {"pywebpush": mod, "scheduled_sweep": types.SimpleNamespace(check=lambda: [])}):
                alert.check()
            saved = json.loads(Path(state_path).read_text())
            self.assertIn(ep, saved.get("push_backoff", {}))

    def test_alert_resubscribe_and_test_clear_stale_backoff(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "petcam.db")
            state_path = os.path.join(d, "alert_state.json")
            ep = "https://web.push.apple.com/reused_endpoint"
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE push_subs(endpoint TEXT PRIMARY KEY, device_id TEXT, sub TEXT, prefs TEXT, created REAL)")
            con.execute("INSERT INTO push_subs VALUES(?,?,?,?,?)",
                        (ep, "dev1", json.dumps({"endpoint": ep}), json.dumps({"camera": True}), 1000.0))
            con.commit()
            con.close()

            class FakeWebPushException(Exception):
                def __init__(self, msg, code):
                    super().__init__(msg)
                    self.response = types.SimpleNamespace(status_code=code)

            def make_mod(handler):
                mod = types.ModuleType("pywebpush")
                mod.WebPushException = FakeWebPushException
                mod.webpush = handler
                return mod

            now_t = [5000.0]
            with patch.object(alert, "DB", db_path), patch.object(alert, "ALERT_STATE", state_path), \
                    patch.object(alert, "log", lambda *a: None), patch.object(alert.time, "time", lambda: now_t[0]):
                # 1. Hit 403 -> enters push_backoff with "at": 5000.0, fails: 1
                with patch.dict(sys.modules, {"pywebpush": make_mod(
                        lambda *a, **kw: (_ for _ in ()).throw(FakeWebPushException("403 BadJwtToken", 403)))}):
                    self.assertEqual(alert.send("Down", "Body", kind="camera"), 0)
                st1 = json.loads(Path(state_path).read_text())
                self.assertEqual(st1["push_backoff"][ep]["at"], 5000.0)
                self.assertEqual(st1["push_backoff"][ep]["fails"], 1)

                # 2. Same endpoint re-subscribes at t=5010 (created=5010 > at=5000) while still inside backoff:
                #    if it fails 403 again, stale backoff was cleared first so fails resets to 1 (not 2).
                now_t[0] = 5020.0
                con = sqlite3.connect(db_path)
                con.execute("INSERT OR REPLACE INTO push_subs VALUES(?,?,?,?,?)",
                            (ep, "dev1", json.dumps({"endpoint": ep}), json.dumps({"camera": True}), 5010.0))
                con.commit()
                con.close()
                with patch.dict(sys.modules, {"pywebpush": make_mod(
                        lambda *a, **kw: (_ for _ in ()).throw(FakeWebPushException("403 BadJwtToken", 403)))}):
                    self.assertEqual(alert.send("Down", "Body", kind="camera"), 0)
                st2 = json.loads(Path(state_path).read_text())
                self.assertEqual(st2["push_backoff"][ep]["at"], 5020.0)
                self.assertEqual(st2["push_backoff"][ep]["fails"], 1, "re-subscription must reset fails to 1, not increment stale backoff")

                # 3. Re-subscribes again at t=5030 (created=5030 > at=5020) and now succeeds -> clears backoff & delivers!
                now_t[0] = 5040.0
                con = sqlite3.connect(db_path)
                con.execute("INSERT OR REPLACE INTO push_subs VALUES(?,?,?,?,?)",
                            (ep, "dev1", json.dumps({"endpoint": ep}), json.dumps({"camera": True}), 5030.0))
                con.commit()
                con.close()
                with patch.dict(sys.modules, {"pywebpush": make_mod(lambda *a, **kw: None)}):
                    self.assertEqual(alert.send("Down", "Body", kind="camera"), 1)
                st3 = json.loads(Path(state_path).read_text())
                self.assertNotIn(ep, st3.get("push_backoff", {}))

                # 4. Hit 403 again, then explicit kind="test" (alert.py --test) clears stale backoff & delivers immediately.
                with patch.dict(sys.modules, {"pywebpush": make_mod(
                        lambda *a, **kw: (_ for _ in ()).throw(FakeWebPushException("403 BadJwtToken", 403)))}):
                    self.assertEqual(alert.send("Down", "Body", kind="camera"), 0)
                self.assertIn(ep, json.loads(Path(state_path).read_text())["push_backoff"])
                now_t[0] = 5050.0
                with patch.dict(sys.modules, {"pywebpush": make_mod(lambda *a, **kw: None)}):
                    self.assertEqual(alert.send("Test", "Body", kind="test", only_device="dev1"), 1)
                st4 = json.loads(Path(state_path).read_text())
                self.assertNotIn(ep, st4.get("push_backoff", {}))


if __name__ == "__main__":
    unittest.main()
