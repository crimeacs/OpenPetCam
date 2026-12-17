"""Offline YOLOX output checks, with no model or runtime installed."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
from detector import Detector


class DetectorPostprocess(unittest.TestCase):
    def setUp(self):
        self.det = Detector.__new__(Detector)
        self.det.input = "images"
        self.det.shape = (32, 32)
        self.det._grid_cache = {}
        self.det.sess = Mock()
        self.img = Image.new("RGB", (32, 32))
        self.rows = self.output(21)

    def output(self, count):
        rows = np.zeros((count, 85), dtype=np.float32)
        rows[:, :2] = .5
        self.det.sess.run.return_value = [rows[None]]
        return rows

    def test_no_box_decode_when_even_a_perfect_class_score_cannot_pass(self):
        self.rows[:, 4] = np.nextafter(np.float32(.125), np.float32(0))
        self.rows[:, 5 + 16] = 1
        with patch.object(np, "exp", wraps=np.exp) as decode:
            self.assertEqual(self.det.detect(self.img, min_score=.125), [])
        decode.assert_not_called()

    def test_sparse_winners_use_original_grids_class_ties_and_score_order(self):
        # 16, 4 and 1 anchors at strides 8, 16 and 32. Keep both scores on the boundary.
        self.rows[1, [4, 5 + 15, 5 + 16]] = [.5, .25, .25]  # cat wins tie with dog
        self.rows[3, [4, 5 + 16, 5 + 56]] = [1, .75, 1]  # non-target wins
        self.rows[8, [4, 5 + 16]] = [.5, .125]  # product too low
        self.rows[19, [4, 5]] = [.125, 1]
        self.rows[20, [4, 5 + 16]] = [.75, .5]
        self.assertEqual(self.det.detect(self.img, min_score=.125), [
            {"label": "dog", "score": .375, "box": [0., 0., 1., 1.]},
            {"label": "cat", "score": .125, "box": [.25, 0., .5, .25]},
            {"label": "person", "score": .125, "box": [.5, .5, 1., 1.]},
        ])

    def test_one_off_shape_and_overlapping_classes(self):
        rows = self.output(42)
        rows[41, [4, 5 + 16]] = [.75, 1]
        rows[40, [0, 4, 5 + 15]] = [1.5, .5, 1]
        self.assertEqual(self.det.detect(Image.new("RGB", (64, 32)), shape=(32, 64)), [
            {"label": "dog", "score": .75, "box": [.5, 0., 1., 1.]},
        ])

    def test_empty_scores_cannot_hide_a_wrong_model_shape(self):
        self.output(42)
        with self.assertRaises(ValueError):
            self.det.detect(self.img)


if __name__ == "__main__":
    unittest.main()
