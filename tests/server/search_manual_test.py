"""A search must yield to the owner's turn, even if the turn finishes between polls."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
import tracker as T  # noqa: E402
import watch  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402


class ManualTakeover(unittest.TestCase):
    def setUp(self):
        self.w = World(X=1500, pet=99999)
        self.w.t = 100.
        self.tr = tracker_for(self.w)
        self.target = None

    def take_over(self, delay=2., complete=False):
        w = self.w
        if self.target is None and w.busy() and w.t - w.moved >= delay:
            # Joystick.send stops the search and issues a new relative command.
            w.stop()
            self.target = w.X - 117
            w.goto(self.target, w.Y)
            w.manual = w.t
            if complete:
                w.wait_idle()
            return True
        return False

    def check_takeover(self):
        msg = self.tr.search("you asked")
        self.assertIsNotNone(self.target)
        self.assertIn("a person moved", msg)
        self.w.wait_idle()
        self.assertEqual(self.w.X, self.target, "search stopped or replaced the owner's command")
        self.assertTrue(self.tr.user_paused())

    def test_generic_marker_during_pan(self):
        self.tr.tick = self.take_over
        self.check_takeover()

    def test_generic_marker_after_pan_before_next_busy_poll(self):
        def between_polls(seconds):
            self.w.sleep(seconds)
            self.take_over(complete=True)
        self.tr.sleep = between_polls
        self.check_takeover()

    def test_person_moves_while_frame_is_being_judged(self):
        def detect(since):
            if self.take_over():
                return [.4, .4, .6, .6]
        self.tr.find_now = detect
        self.check_takeover()

    def test_person_moves_on_return_after_failed_search(self):
        def during_park():
            if self.w.tx == 1500:
                self.take_over()
        self.tr.tick = during_park
        self.check_takeover()

    def test_manual_marker_wins_even_during_the_first_second(self):
        self.w.manual_moved_at = lambda: getattr(self.w, "manual", -1e9)
        self.tr.tick = lambda: self.take_over(.25)
        self.check_takeover()
        self.w.advance(T.USER_PAUSE)
        self.assertFalse(self.tr.user_paused())

    def test_app_and_watcher_distinguish_two_simultaneous_moves(self):
        self.tr.cam = watch.CamAdapter()
        self.w.t = self.tr.own_move_t = 105.
        with tempfile.TemporaryDirectory() as d, patch.object(watch, "MOVED", d + "/moved"), \
                patch.object(watch.camapi, "MOVED_FILE", d + "/moved"):
            watch.camapi.note_camera_moved()
            os.utime(watch.MOVED, (105., 105.))
            self.assertFalse(self.tr.user_paused())
            watch.camapi.note_camera_moved(manual=True)
            os.utime(watch.MOVED, (105., 105.))
            os.utime(watch.MOVED + ".manual", (105., 105.))
            self.assertTrue(self.tr.user_paused())

    def test_find_overrides_only_moves_older_than_the_request(self):
        w = self.w
        wa = watch.Watch.__new__(watch.Watch)
        wa.tracker, wa.search_rec, wa.last_find_req = self.tr, None, 105.
        wa.privacy_on = lambda: False
        wa.sound_search_label = wa.note_search_find = lambda *a: None
        w.t, w.pet = 108., w.X
        with tempfile.TemporaryDirectory() as d, patch.object(watch, "MOVED", d + "/moved"), \
                patch.object(watch, "now", lambda: w.t), patch.object(watch, "log"), patch.object(watch, "add_event"):
            manual = watch.MOVED + ".manual"
            Path(manual).touch()
            w.manual_moved_at = lambda: os.path.getmtime(manual)
            os.utime(manual, (104., 104.))
            wa.find(None, None)
            self.assertTrue(wa.find_result["found"])
            os.utime(manual, (106., 106.))  # newer than the tap, older than the watcher cycle
            wa.find(None, None)
            self.assertIn("a person moved", wa.find_result["result"])
            self.assertEqual(watch.CamAdapter().manual_moved_at(), 106.)


if __name__ == "__main__":
    unittest.main()
