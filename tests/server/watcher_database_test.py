"""Exercise watcher SQLite lifetimes with a local database and synthetic frames."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
import watch


class EndLoop(BaseException):
    pass


class WatcherDatabase(unittest.TestCase):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.t, self.paused = 1000., False
        paths = {k: f"{d}/{k}" for k in ("DB", "LIVE", "PREVIEW", "HEARTBEAT", "MOVED", "SNAPS",
                 "SETTINGS", "ZONES", "CLIPS", "TIMELAPSE", "HIGHLIGHTS", "HOUSE_FILE")}
        self.enterContext(patch.multiple(
            watch, **paths, STATE=d, now=lambda: self.t, privacy_flag=lambda: self.paused,
            Detector=Mock(), Verifier=Mock(side_effect=OSError), IMAGING_EVERY=1e9, log=Mock(),
            SOUNDFIND=None, DISK=watch.clipmedia.FreeSpace(d), disk_ok=lambda _: False))
        self.enterContext(patch.object(watch.soundfind, "SoundFind", return_value=None))
        self.enterContext(patch.object(watch.threading.Thread, "start"))
        self.enterContext(patch.object(watch.time, "sleep"))
        self.w = w = watch.Watch()
        w.frames.latest = lambda: Image.new("RGB", (160, 90))
        w.frames.got = self.t, .55, "push"
        w.frames.got_jpeg = b"synthetic"
        w.frames.wake.wait = lambda timeout: None
        w.det.detect.return_value = []
        w.last_house = watch.time.strftime("%Y-%m-%d")
        w.find_requested = lambda t: False
        w.on_failure = Mock()
        self.handles = []
        original = w.record_pose_observation

        def record(con, *args):
            self.handles.append(con)
            original(con, *args)
        w.record_pose_observation = record

    def loop(self, count, after=lambda n: None):
        n = 0

        def advance():
            nonlocal n
            n += 1
            after(n)
            if n >= count:
                raise EndLoop
            self.t += 3
            self.w.frames.got = self.t, .55, "push"
        self.w.frames.wake.clear = advance
        with self.assertRaises(EndLoop):
            self.w.start()
        for con in set(self.handles):
            self.assert_closed(con)

    def assert_closed(self, con):
        with self.assertRaises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")

    def test_frame_that_reveals_drift_is_not_a_trusted_pose(self):
        w = self.w
        w.pose, w.pose_t = (1400, 400), self.t - 3
        w.current_pose = lambda t: w.pose
        with patch.object(watch.camapi, "STATE_DIR", watch.STATE):
            def detect(*args):
                self.assertTrue(w.last_pose_settled[1])
                watch.camapi.flag_pan_mismatch()
            w.check_alignment = detect
            self.loop(1)
        with closing(sqlite3.connect(watch.DB)) as con:
            self.assertEqual(con.execute("SELECT pose_settled FROM pose_observation").fetchall(), [(0,)])
        self.assertIsNone(w.pose)
        self.assertFalse(w.last_pose_settled[1])

    def test_reuse_is_bounded_and_never_keeps_a_transaction(self):
        def after(n):
            with closing(sqlite3.connect(watch.DB, timeout=0, isolation_level=None)) as reader:
                self.assertEqual(reader.execute("SELECT count(*) FROM obs").fetchone(), (n,))
                reader.execute("INSERT INTO events(ts,kind) VALUES(1,'test')")
                self.assertEqual(reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        self.loop(watch.DB_REUSE_CYCLES + 1, after)
        self.assertEqual(len(set(self.handles[:-1])), 1)
        self.assertIsNot(self.handles[0], self.handles[-1])
        self.w.on_failure.assert_not_called()

    def test_write_failure_discards_connection_and_next_cycle_recovers(self):
        def fail_once(n):
            if n == 1:
                # Install from a second handle while the first is cached.
                with closing(watch.db()) as writer:
                    writer.execute("""CREATE TRIGGER fail_once BEFORE INSERT ON obs WHEN NEW.ts = 1003
                                      BEGIN SELECT RAISE(FAIL, 'write failed'); END""")
            if n == 2:
                self.assert_closed(self.handles[-1])
        self.loop(3, fail_once)
        self.w.on_failure.assert_called_once()
        self.assertIsNot(self.handles[1], self.handles[2])
        with closing(watch.db()) as reader:
            self.assertEqual(reader.execute("SELECT ts FROM obs ORDER BY ts").fetchall(), [(1000.,), (1006.,)])

    def test_low_space_and_pause_release_the_connection(self):
        def after(n):
            watch.DISK.low = n == 1
            if n == 2:
                self.assert_closed(self.handles[-1])
            if n == 3:
                self.paused = True
            if n == 4:
                self.assert_closed(self.handles[-1])
        self.loop(4, after)
        self.assertEqual(len(self.handles), 3)
        self.assertIsNot(self.handles[1], self.handles[2])
        self.w.on_failure.assert_not_called()

    def test_standalone_cycle_still_closes_handle(self):
        watch.init_db()
        self.w.cycle()
        self.assert_closed(self.handles[0])


if __name__ == "__main__":
    unittest.main()
