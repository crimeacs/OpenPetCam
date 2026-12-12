"""The Room heat map must never give a rejected detection's time to an earlier point."""
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
import roomapi  # noqa: E402

BOX = "[0.2,0.1,0.4,0.5]"
OTHER = "[0.3,0.3,0.6,0.7]"


class RoomDwellTest(unittest.TestCase):
    def positions(self, observations, poses=None):
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript("CREATE TABLE obs(ts REAL, box TEXT, present INT, moving INT);"
                          "CREATE TABLE track(ts REAL, pan INT, tilt INT);")
        con.executemany("INSERT INTO obs VALUES(?,?,1,0)", observations)
        con.executemany("INSERT INTO track VALUES(?,?,?)", poses or [(t, 100, 200) for t in range(0, 100, 2)])

        def project(cam, pan, tilt, box, *args):
            return None if box[0] == 0.3 else (1.0, 2.0)

        with patch.object(roomapi, "bundle", return_value=({"floor_height_m": 1}, object())), \
             patch.object(roomapi, "floor_point", side_effect=project):
            return roomapi.positions(con, 0, 100)

    def test_repeated_rejected_boxes_do_not_extend_last_valid_point(self):
        rows = self.positions([(1, BOX), (2, OTHER), (4, OTHER)])
        self.assertEqual([row[4] for row in rows], [1.5])

    def test_a_long_gap_or_absence_splits_two_detections(self):
        rows = self.positions([(1, BOX), (3, None), (5, BOX), (40, BOX), (42, BOX)])
        self.assertEqual([(r[0], r[4]) for r in rows], [(1, 1.5), (5, 1.5), (40, 3.5)])

    def test_unavailable_pose_or_isolated_spike_is_not_a_settled_camera(self):
        for pan in (None, 200):
            with self.subTest(pan=pan):
                rows = self.positions([(2, BOX)], [(0, 100, 100), (2, pan, 100), (4, 100, 100)])
                self.assertEqual(rows, [])
        self.assertEqual(self.positions([(2, BOX)], [(0, None, None), (2, None, None)]), [])

    def test_invalid_boxes_are_skipped(self):
        rows = self.positions([(1, "null"), (2, "[1]"), (3, "[0,0,1,2]"), (4, BOX)])
        self.assertEqual([row[0] for row in rows], [4])

    def test_repeated_box_stays_at_one_pose(self):
        poses = [(t, 100 if t < 6 else 200, 100) for t in range(0, 16, 2)]
        rows = self.positions([(1, BOX), (2, BOX), (9, BOX), (11, BOX)], poses)
        self.assertEqual([(r[0], r[4]) for r in rows], [(1, 2.5), (9, 3.5)])


if __name__ == "__main__":
    unittest.main()
