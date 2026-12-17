"""A held rest, a new Find or a person's move supersedes the old chase."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
import tracker as T  # noqa: E402
import watch  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402


class ChaseInterrupt(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.tr = tracker_for(self.w)
        self.w.advance(1)

    def begin_chase(self):
        w, tr = self.w, self.tr
        self.assertIn("chase: motion", tr.step(None, False, motion=(w.t - .2, -.43, 0)))
        w.advance(3)
        w.pet = w.X  # the first turn brought her into view

    def check_stays_put(self):
        w, tr = self.w, self.tr
        w.advance(3)
        self.assertIsNone(tr.step(None, False))  # detector miss, even with no hold
        self.assertIsNotNone(w.box())
        self.assertEqual(len(w.moves), 1)
        self.assertIsNone(tr.chase_origin)

    def test_unrelated_edge_motion_while_rest_patch_is_unchanged(self):
        w, tr = self.w, self.tr
        wa = watch.Watch.__new__(watch.Watch)
        wa.setting = lambda key, default: default
        wa.camera_moved_near = lambda *a, **kw: False
        room = Image.new("L", (160, 90))
        pet = room.copy()
        pet.paste(255, (68, 36, 80, 54))
        tr.step(w.box(), False, box_t=w.t)
        wa.still_hold(w.t, pet, {"box": w.box()}, False)
        w.advance(watch.DETECT_STILL)
        self.assertEqual(wa.still_hold(w.t, pet, None, False), w.box())
        self.assertTrue(wa.search_known(w.t))
        self.assertIsNone(tr.step(None, False, known=wa.search_known(w.t), motion=(w.t - .2, -.43, 0)))
        self.assertFalse(w.moves)
        w.advance(3)
        self.assertIsNone(wa.still_hold(w.t, room, None, False))
        self.assertFalse(wa.search_known(w.t))
        self.assertIn("chase: motion", tr.step(None, False, known=wa.search_known(w.t), motion=(w.t - .2, -.43, 0)))

    def test_hold_outweighs_estimates_but_not_a_new_sighting(self):
        w, tr = self.w, self.tr
        tr.step(w.box(), False, box_t=w.t)
        seen = tr.last_seen_t
        w.advance(2)
        fast = (.37, 0, 2, 2, w.t - .1, .16, .2)
        self.assertIsNone(tr.step(None, False, known=True, weak=[w.box()], fast=fast))
        self.assertEqual(tr.last_seen_t, seen)
        w.advance(1)
        w.pet -= 250
        self.assertIn("track: aim", tr.step(w.box(), True, known=True, box_t=w.t))

    def test_repeated_motion_from_before_the_hold_ended_is_ignored(self):
        w, tr = self.w, self.tr
        edge = (w.t - .2, -.43, 0)
        self.assertIsNone(tr.step(None, False, motion=edge, known=True))
        w.advance(1)
        self.assertIsNone(tr.step(None, False, motion=edge))  # frame reader repeats its last centroid
        w.advance(1)
        self.assertIn("chase: motion", tr.step(None, False, motion=(w.t - .2, -.43, 0)))

    def test_hold_still_allows_sound_recheck(self):
        w, tr = self.w, self.tr
        w.advance(T.SEARCH_AFTER + 1)
        self.assertIn("found her where the camera already was", tr.step(None, False, known=True, sound=True))
        self.assertFalse(w.moves)

    def test_older_hold_blocks_chase_but_allows_due_search(self):
        w, tr = self.w, self.tr
        wa = watch.Watch.__new__(watch.Watch)
        wa.setting = lambda key, default: default
        wa.camera_moved_near = lambda *a, **kw: False
        room = Image.new("L", (160, 90))
        wa.still_hold(w.t, room, {"box": w.box()}, False)
        w.advance(T.SEARCH_EVERY + 10)
        tr.last_search = w.t - 10
        held = wa.still_hold(w.t, room, None, False)
        self.assertIsNotNone(held)
        self.assertFalse(wa.search_known(w.t))
        motion = (w.t - .2, -.43, 0)
        self.assertIsNone(tr.step(None, False, motion=motion, known=wa.search_known(w.t), held=True))
        w.advance(T.SEARCH_EVERY)
        self.assertIn("found her where the camera already was", tr.step(None, False, held=True))
        self.assertFalse(w.moves)

    def test_confirmed_find_cancels_previous_turns(self):
        self.begin_chase()
        self.assertIn("found her", self.tr.search("you asked"))
        self.check_stays_put()

    def test_cancelling_chase_preserves_search_direction(self):
        for heading in (.3, -.3):
            w = World(pet=99999)
            tr = tracker_for(w)
            tr.last_seen_c, tr.last_moving = (heading, 0), True
            first = tr.sweep_plan(w.Y)[0]
            self.assertIn("not found", tr.search("you asked"))
            self.assertEqual(w.moves[0], ("goto", first[0]))
            self.assertFalse(tr.last_moving)

    def test_long_absence_shortens_only_unverified_motion_chases(self):
        for age, turns in ((301, 2), (30, 3)):
            with self.subTest(age=age):
                w = World(pet=99999)
                tr = tracker_for(w)
                w.advance(age)
                tr.last_search = w.t
                tr.step(None, False, motion=(w.t - .2, .43, 0))
                for _ in range(turns):
                    w.advance(3)
                    tr.step(None, False)
                self.assertEqual([kind for kind, x in w.moves], ["aim"] * turns + ["goto"])
                w.wait_idle()
                self.assertEqual(w.position(), (1850, 500))
                self.assertEqual(len(tr.chase_misses), 1)

    def test_find_already_in_view_also_cancels_previous_turns(self):
        self.begin_chase()
        wa = watch.Watch.__new__(watch.Watch)
        wa.tracker, wa.search_rec = self.tr, None
        self.tr.failed_searches = T.GIVE_UP_AFTER
        self.tr.activity_search_used = True
        self.tr.last_search = self.w.t
        wa.privacy_on = lambda: False
        wa.sound_search_label = lambda act: None
        with patch.object(watch, "MOVED", ""), patch.object(watch, "now", lambda: self.w.t), \
                patch.object(watch, "log"), patch.object(watch, "add_event"):
            wa.find(None, {"box": self.w.box()})
        self.assertTrue(wa.find_result["found"])
        self.assertEqual(self.tr.failed_searches, 0)
        self.assertFalse(self.tr.activity_search_used)
        self.check_stays_put()

    def test_user_pause_does_not_resume_an_old_chase(self):
        self.begin_chase()
        w, tr = self.w, self.tr
        tr.last_search = w.t  # isolate the chase from a due timer search
        w.X = w.tx = w.pet = 1750
        w.moved = w.t
        self.assertIn("paused", tr.step(None, False))
        w.advance(T.USER_PAUSE - 1)
        self.assertIsNone(tr.step(None, False, sound=True))
        self.check_stays_put()


if __name__ == "__main__":
    unittest.main()
