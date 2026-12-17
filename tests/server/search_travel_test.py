"""Search can shorten travel while retaining priority, all stops and fresh confirmation."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
import tracker as T  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402


class SearchTravel(unittest.TestCase):
    def route(self, room=True, sound=False):
        w = World(X=1000, pet=99999)
        tr = tracker_for(w)
        tr.search_plan = {"used": sound}
        tr.search_stops = lambda: [{"x": x, "y": 500, "map": i < 3}
                                   for i, x in enumerate([1010, 2400, 400, 2900, 1600])]
        tr.sweep_plan = lambda y: []
        tr.not_found_note = lambda: ""

        def missed(after):
            if len(w.moves) == 1 and not tr.search_slips:
                tr.note_slip()
            return w.find_pet(after)

        tr.find_pet = missed
        with patch.object(T, "ROOM_MAP", object() if room else None):
            self.assertIn("pan slip", tr.search("test"))
        return [x for _, x in w.moves]

    def test_first_map_priority_then_nearby_stops_no_slip_retry(self):
        # Already looked at 1010. Give the first remaining map stop priority even though 1600 is closer.
        self.assertEqual(self.route(), [2400, 2900, 1600, 400, 1000])

    def test_sound_and_unmapped_orders_preserved(self):
        for kwargs in ({"room": False}, {"sound": True}):
            self.assertEqual(self.route(**kwargs), [2400, 400, 2900, 1600, 1000])

    def test_centered_glimpse_gets_a_fresh_look_without_aiming(self):
        w = World(X=1000, pet=1050)
        tr = tracker_for(w)
        tr.last_glimpse = w.box()
        self.assertIn("found her", tr._glimpse(w.t, "here", "test"))
        self.assertGreaterEqual(w.t, T.SETTLE + 0.7)
        self.assertEqual(w.moves, [])

    def test_confirmation_across_looks_requires_closer_alignment(self):
        w = World(X=1000, pet=1000)
        fw, fh = w.frame_steps()
        box = w.box()
        for dx, dy, expected in ((.12, 0, False), (0, .12, False), (.08, .08, True)):
            with self.subTest(dx=dx, dy=dy):
                tr = tracker_for(w)
                tr.search_hits = [(w.X - dx * fw, w.Y - dy * fh, w.t)]
                frames = iter([box, None, None, None])
                tr.find_pet = lambda after: next(frames)
                self.assertEqual(tr.look() is not None, expected)

        # Two fresh frames at a single stop still allow her to move within the look.
        tr = tracker_for(w)
        frames = iter([box, [.54, .4, .70, .6]])
        tr.find_pet = lambda after: next(frames)
        self.assertIsNotNone(tr.look())

    def test_map_match_cannot_overrule_conflicting_fresh_boxes(self):
        w = World(X=1000, pet=1000)
        match = w.box()
        other = [.20, .40, .36, .60]
        for third in (None, match, other):
            with self.subTest(third=third):
                tr = tracker_for(w)
                tr.search_hits = [(w.X, w.Y, w.t)]
                frames = iter([other, match, third, None])
                tr.find_pet = lambda after: next(frames)
                self.assertEqual(tr.look(), third)

    def test_pause_and_look_before_backtracking_if_box_still_fits(self):
        w = World(X=1000, pet=99999)
        tr = tracker_for(w)
        tr.search_hits = []
        tr._back_to_sighting([.65, .4, .85, .6], 900, 500, 0, 1)
        self.assertEqual(w.moves, [])
        self.assertEqual(len(tr.search_hits), 1)
        # Same centre but a large, clipped box needs immediate correction.
        tr._back_to_sighting([.5, .4, 1., .6], 900, 500, 0, 1)
        self.assertEqual(len(w.moves), 1)

    def test_resume_interpolates_from_new_pan_start(self):
        w = World(X=1000, pet=99999)
        tr = tracker_for(w)
        starts = []

        def glimpse(since):
            if w.t - w.moved > 0.8 and len(starts) < 2:
                starts.append((w.position(), w.moved))
                return [.4, .4, .6, .6]

        tr.find_now = glimpse
        with patch.object(tr, "_back_to_sighting", wraps=tr._back_to_sighting) as back:
            tr._scan_to(3000, 500, w.t, "test")
        self.assertEqual(back.call_count, 2)
        self.assertEqual(back.call_args.args[1:4], (*starts[0][0], starts[1][1]))


if __name__ == "__main__":
    unittest.main()
