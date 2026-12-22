"""The camera services cannot fill the disk (2026-11-16: 100% full from failed clip captures kept 3 times each).
  python3 tests/server/disk_guard_test.py
1. a failed event capture with 3 retries leaves no media behind, only its receipt;
2. below DISK_MIN_FREE no clip, candidate, snapshot or thumbnail is written, and the watcher cycle still publishes;
3. the bounded retention pass never deletes anything newer than its retention window, and stays within its budget.
"""
import collections
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(HERE))
import clipmedia  # noqa: E402
import watch  # noqa: E402


def short_info(duration=40):
    """What ffprobe reported for the rejected captures: a valid file, shorter than the requested window."""
    return {"streams": [{"codec_type": "video", "codec_name": "h264", "duration": str(duration), "start_time": "0"}],
            "format": {"duration": str(duration), "start_time": "0"},
            "video_timeline": {"usable_packets": 30, "unique_pts": 30, "invalid_packets": 0, "first_pts_s": 0.,
                               "last_end_s": duration, "covered_duration_s": duration, "largest_gap_s": 0.}}


Usage = collections.namedtuple("Usage", "total used free")


def low_disk(clock=lambda: 1000.0, lines=None):
    total = 10_000_000_000
    return clipmedia.FreeSpace("/", log=(lambda *a: lines.append(a)) if lines is not None else (lambda *a: None),
                               clock=clock, usage=lambda p: Usage(total, total - 100_000_000, 100_000_000))


def media_files(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file() and not p.name.endswith(".json"))


class FailedCaptureTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for field, value in (("CLIPS", str(self.root / "clips")), ("DB", str(self.root / "test.db"))):
            p = patch.object(watch, field, value)
            p.start()
            self.addCleanup(p.stop)
        free = getattr(clipmedia, "FreeSpace", None)   # absent before the guard: the capture test still runs
        p = patch.object(watch, "DISK", free and free(str(self.root), usage=lambda _: Usage(1e12, 0, 1e12)), create=True)
        p.start()
        self.addCleanup(p.stop)
        watch.init_db()
        con = watch.db()
        con.execute("INSERT INTO events(id,ts,kind) VALUES(1,1000,'barking')")
        con.close()

    def run_failed_capture(self):
        worker = watch.Clips()
        worker.want(1, 1000)
        with patch.object(watch.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(b"x" * 20000)) as fetch, \
                patch.object(clipmedia, "probe", return_value=short_info()), patch("time.sleep"), \
                patch.object(watch, "log", lambda *a: None), \
                patch.object(worker.jobs, "get", side_effect=[(1, 992), StopIteration]):
            with self.assertRaises(StopIteration):
                worker.run()
        return fetch.call_count

    def test_failed_capture_with_three_retries_leaves_no_stray_files(self):
        self.assertEqual(self.run_failed_capture(), 3, "the capture was retried three times")
        self.assertEqual(media_files(self.root / "clips"), [], "a rejected capture left its attempt files on disk")
        receipts = list((self.root / "clips").rglob("*.capture.json"))
        self.assertEqual(len(receipts), 1, "the receipt (sizes, hashes, durations) stays for diagnosis")
        receipt = json.loads(receipts[0].read_text())
        self.assertEqual(len(receipt["attempts"]), 3)
        self.assertIsNone(receipt["source_file"], "the receipt must not point at a deleted file")
        self.assertEqual([a.get("file") is not None for a in receipt["attempts"]], [True, False, False],
                         "byte-identical retries are compared by hash, not written again")
        self.assertTrue(receipt["attempts"][0]["removed"])
        self.assertEqual([a.get("same_as") for a in receipt["attempts"][1:]], [1, 1])
        con = watch.db()
        detail = json.loads(con.execute("SELECT detail FROM events WHERE id=1").fetchone()[0])
        con.close()
        self.assertTrue(detail["clip_unusable"])
        self.assertIn("recording", detail["clip_warning"].lower())

    def test_complete_capture_keeps_exactly_one_source(self):
        source = self.root / "c" / "x.source.mp4"
        replies = [b"a" * 20000, b"b" * 20000]
        infos = [short_info(40), short_info(watch.CLIP_LEN)]
        with patch.object(clipmedia, "probe", side_effect=lambda p: infos.pop(0)), patch("time.sleep"):
            r = clipmedia.collect_recording(lambda: replies.pop(0), source, watch.CLIP_LEN, self.root / "c" / "r.json",
                                            keep="complete")
        self.assertTrue(r["duration_complete"])
        self.assertEqual(media_files(self.root / "c"), ["x.source.mp4"])
        self.assertEqual(source.read_bytes(), b"b" * 20000)

    def test_low_disk_skips_the_capture_without_fetching(self):
        lines = []
        with patch.object(watch, "DISK", low_disk(lines=lines)):
            self.assertEqual(self.run_failed_capture(), 0, "a clip was fetched with the disk nearly full")
        self.assertFalse((self.root / "clips").exists() and media_files(self.root / "clips"))
        con = watch.db()
        detail = json.loads(con.execute("SELECT detail FROM events WHERE id=1").fetchone()[0])
        con.close()
        self.assertIn("disk", detail["clip_warning"].lower())
        self.assertEqual(len(lines), 1)


class LowDiskTest(unittest.TestCase):
    def test_guard_counts_and_logs_once_a_minute(self):
        t = [1000.0]
        lines = []
        g = low_disk(clock=lambda: t[0], lines=lines)
        for i in range(120):                 # 6 minutes of 3 s cycles
            self.assertFalse(g.ok("snap"))
            t[0] += 3
        self.assertEqual(g.skipped["snap"], 120)
        self.assertEqual(len(lines), 6, "one log line per minute, not one per skipped write")

    def test_guard_floor_is_5_percent_or_500_mb(self):
        self.assertEqual(clipmedia.min_free(4e9), 500e6)
        self.assertEqual(clipmedia.min_free(40e9), 2e9)
        ok = clipmedia.FreeSpace("/", usage=lambda p: Usage(40e9, 37e9, 3e9))
        self.assertTrue(ok.ok("clip"))
        broken = clipmedia.FreeSpace("/", usage=lambda p: (_ for _ in ()).throw(OSError("no statvfs")))
        self.assertTrue(broken.ok("clip"), "an unreadable free space must not stop writes (nor raise)")

    def test_watcher_cycle_keeps_publishing_and_writes_nothing_new(self):
        from tracker_test import World
        import tracker as T
        from PIL import Image
        d = tempfile.mkdtemp()
        world = World()
        world.t = 10000.0
        saved = {k: getattr(watch, k) for k in ("now", "HEARTBEAT", "MOVED", "db", "add_event", "log", "LIVE", "SNAPS",
                                                "CANDIDATES", "CLIPS", "DISK")}
        self.addCleanup(lambda: [setattr(watch, k, v) for k, v in saved.items()])
        watch.now = lambda: world.t
        watch.HEARTBEAT, watch.MOVED, watch.LIVE = (os.path.join(d, n) for n in ("heartbeat", "moved", "live.json"))
        watch.SNAPS, watch.CANDIDATES, watch.CLIPS = (os.path.join(d, n) for n in ("snaps", "candidates", "clips"))
        watch.DISK = low_disk(clock=lambda: world.t)
        rows = []
        con = types.SimpleNamespace(execute=lambda *a: rows.append(a), close=lambda: None)
        watch.db = lambda: con
        watch.add_event = lambda *a: None
        watch.log = lambda *a: None
        w = watch.Watch.__new__(watch.Watch)
        w.tracker = T.Tracker(world, world.find_pet, lambda: world.t, log=lambda m: None, sleep=world.sleep)
        w.tracker.search = lambda reason: "search: not found"
        w.present, w.last_seen, w.present_since, w.gone_since = False, None, None, world.t - 1000
        w.rest_since, w.moving_since = None, None
        w.cam_moves, w.move_box0 = collections.deque(maxlen=20), None
        w.dog_sound_pending = False
        w.source, w.frame_mode = "stream", "push"
        w.offline, w.last_motion_t, w.last_detect = False, 0.0, 0.0
        w.prev_small, w.prev_box, w.verifier = None, None, None
        w.last_found, w.policy_arm, w.ppo, w.code_version = [], "base", None, "test"
        w.last_imaging, w.last_house = world.t, time.strftime("%Y-%m-%d")
        w.minute, w.acc, w.last_candidate_save = None, None, 0.0
        w.audio = types.SimpleNamespace(take_minute=lambda: (None, 0), last_ok=world.t)
        w.view_blocked, w.imaging, w.find_result, w.last_bark = False, None, None, None
        w.pub_lock = threading.Lock()
        w.clips = watch.Clips()             # events still queue a clip; the worker skips it (FailedCaptureTest)
        w.det = types.SimpleNamespace(detect=lambda *a, **k: [{"label": "dog", "score": 1.0, "box": [0.4, 0.4, 0.6, 0.6]}])
        w.frames = types.SimpleNamespace(latest=lambda: Image.new("RGB", (160, 90)), got_jpeg=b"test",
                                         got=(world.t, 0.55, "push"), motion_c=None,
                                         motion_track=types.SimpleNamespace(anchor=lambda *a: None, estimate=lambda *a: None),
                                         want=lambda *a: None, want_fast=lambda *a: None)
        w.check_frozen = lambda *a: False
        w.check_blocked = lambda *a, **k: None
        w.camera_moved_recently = lambda: False
        w.privacy_on = lambda: False
        w.setting = lambda *a: True
        w.find_requested = lambda *a: False
        w.apply_policy = lambda *a: None
        w.current_pose = lambda *a: (1850, 500)
        for method in ("save_search_evidence", "check_zones", "drain_events"):
            setattr(w, method, lambda *a, **k: None)
        published = []
        for i in range(25):                  # more than a minute of cycles: a minute row and a snapshot are due
            w.cycle()
            published.append(json.loads(Path(watch.LIVE).read_text())["t"])
            w.save_candidate(b"jpeg", world.t)
            w.search_snap(world.t)
            self.assertIsNone(w.save_thumb(b"jpeg", world.t, "appeared"))
            world.t += 3
        self.assertEqual(len(set(published)), 25, "the watcher stopped publishing on a nearly full disk")
        self.assertTrue(os.path.exists(watch.HEARTBEAT))
        self.assertTrue(any("INSERT OR REPLACE INTO minute" in str(r[0]) for r in rows), "the database must keep running")
        written = [os.path.join(r, n) for k in ("snaps", "candidates", "clips")
                   for r, _, ns in os.walk(os.path.join(d, k)) for n in ns]
        self.assertEqual(written, [], "an optional file was written below DISK_MIN_FREE")
        self.assertGreater(sum(watch.DISK.skipped.values()), 0)


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = time.mktime((2026, 11, 18, 12, 0, 0, 0, 0, -1))

    def day(self, ago, fmt="%Y-%m-%d"):
        return time.strftime(fmt, time.localtime(self.now - ago * 86400))

    def fill(self, folder, name, n=3):
        p = self.root / folder / name
        p.mkdir(parents=True)
        for i in range(n):
            (p / f"{i:02d}.jpg").write_bytes(b"x" * 10)

    def test_prune_never_deletes_inside_the_retention_window(self):
        r = watch.RETAIN
        keep = {"snaps": [self.day(r["snaps_days"] - 1), self.day(0)],
                "candidates": [self.day(r["clips_days"] - 1)],
                "clips": [self.day(r["clips_days"] - 1), self.day(1)],
                "reports": [self.day(clipmedia.REPORT_DAYS - 1, "%Y%m%d") + "-101010"]}
        old = {"snaps": [self.day(r["snaps_days"] + 1)], "candidates": [self.day(r["clips_days"] + 2)],
               "clips": [self.day(r["clips_days"] + 1)], "reports": [self.day(clipmedia.REPORT_DAYS + 1, "%Y%m%d") + "-101010"]}
        for folder, names in list(keep.items()) + list(old.items()):
            for name in names:
                self.fill(folder, name)
        (self.root / "reports" / "notes.txt").write_text("not a report")      # outside the rule: untouched
        dirs = {k: str(self.root / k) for k in keep}
        hb = str(self.root / "prune_ok")
        for _ in range(3):
            clipmedia.prune_pass(dirs, r, now=self.now, heartbeat=hb)
        for folder, names in keep.items():
            for name in names:
                self.assertEqual(len(list((self.root / folder / name).iterdir())), 3, f"{folder}/{name} was pruned early")
        for folder, names in old.items():
            for name in names:
                self.assertFalse((self.root / folder / name).exists(), f"{folder}/{name} is past retention")
        self.assertTrue((self.root / "reports" / "notes.txt").exists())
        self.assertAlmostEqual(json.loads(Path(hb).read_text())["t"], self.now)

    def test_prune_is_bounded_per_pass(self):
        self.fill("snaps", self.day(30), n=500)
        dirs = {"snaps": str(self.root / "snaps")}
        r = clipmedia.prune_pass(dirs, watch.RETAIN, now=self.now, budget=200)
        self.assertEqual(r["deleted"], 200)
        self.assertEqual(len(list((self.root / "snaps" / self.day(30)).iterdir())), 300)
        clipmedia.prune_pass(dirs, watch.RETAIN, now=self.now, budget=200)
        r = clipmedia.prune_pass(dirs, watch.RETAIN, now=self.now, budget=200)
        self.assertEqual(r["deleted"], 101, "100 files and the emptied folder")
        self.assertFalse((self.root / "snaps" / self.day(30)).exists())

    def test_alert_checks_the_prune_heartbeat_and_low_disk(self):
        import alert
        hb = str(self.root / "prune_ok")
        sent = []
        st = {}
        with patch.object(alert, "PRUNE_HEARTBEAT", hb), patch.object(alert, "send", lambda *a, **k: sent.append(a)):
            alert.check_disk(st)
            self.assertEqual(sent, [], "no heartbeat yet (never ran): no alert")
            clipmedia.prune_pass({}, watch.RETAIN, heartbeat=hb, guard=low_disk(clock=time.time))
            alert.check_disk(st)
            self.assertEqual([a[0] for a in sent], [f"{alert.APP}: the server's disk is nearly full"])
            old = time.time() - alert.PRUNE_STALE - 60
            os.utime(hb, (old, old))
            alert.check_disk(st)
            self.assertIn(f"{alert.APP}: old files are not being cleaned up", [a[0] for a in sent])
            self.assertEqual(len(sent), 2, "each incident pages once")

    def test_prune_tick_never_raises(self):
        with patch.object(clipmedia, "prune_pass", side_effect=OSError("disk I/O error")), \
                patch.object(watch, "log", lambda *a: None):
            self.assertIsNone(watch.prune_tick())


if __name__ == "__main__":
    unittest.main()
