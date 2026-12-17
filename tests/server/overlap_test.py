"""Recover an actual animal proposal hidden by a person without changing person detections."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
import watch
from detector import Detector


class Overlap(unittest.TestCase):
    def setUp(self):
        det = self.det = Detector.__new__(Detector)
        det.input = "images"
        det.shape = (32, 32)
        det._grid_cache = {}
        det.sess = Mock()
        self.img = Image.new("RGB", (32, 32))
        self.out = np.zeros((21, 85), dtype=np.float32)
        self.out[:, :2] = .5
        # Align anchors over the same object. Only animal class winners qualify.
        self.out[0, [4, 5]] = [1, .75]
        self.out[1, [0, 4, 5 + 15]] = [-.5, 1, .25]
        self.out[2, [0, 4, 5 + 16]] = [-1.5, 1, .5]
        det.sess.run.return_value = [self.out[None]]
        self.person = det.detect(self.img, min_score=.10)
        det.sess.run.reset_mock()

    def test_single_extra_candidate_only_on_request(self):
        self.assertEqual([d["label"] for d in self.person], ["person"])
        rows = self.det.detect(self.img, min_score=.10, recover_overlap=True)
        self.assertEqual(rows[:-1], self.person)
        self.assertEqual(rows[-1]["label"], "dog")
        self.assertTrue(rows[-1]["overlap"])
        self.det.sess.run.assert_called_once()

    def test_keep_existing_animal_and_never_relabel_a_person(self):
        self.out[3, [4, 5 + 15]] = [1, .25]
        rows = self.det.detect(self.img, min_score=.10, recover_overlap=True)
        self.assertEqual(rows, self.det.detect(self.img, min_score=.10))
        self.out[1:4, 5] = .625
        self.assertFalse(any(d["label"] != "person"
                             for d in self.det.detect(self.img, min_score=.10, recover_overlap=True)))

    def test_only_a_fine_tuned_verifier_can_promote_an_overlap(self):
        w = watch.Watch.__new__(watch.Watch)
        w.det, w.det_dynamic = self.det, True
        w.setting = lambda k, default: default
        w.governor_ok = lambda: True
        w.is_decoy = lambda *args: False
        w.verifier = None
        self.assertEqual(w.routine_detections(self.img), self.person)
        w.verifier = Mock(cfg={"mode": "zeroshot"}, threshold=.8)
        w.verifier.prob.return_value = .99
        self.assertEqual(w.routine_detections(self.img), self.person)
        w.verifier.cfg["mode"] = "finetuned"
        self.assertEqual(w.routine_detections(self.img)[-1]["verified"], .99)
        w.verifier.prob.return_value = .7
        self.assertEqual(w.routine_detections(self.img), self.person, "rejection must not leave a weak Follow hint")
        w.verifier.prob.return_value = .99
        w.is_decoy = lambda *args: True
        self.assertEqual(w.routine_detections(self.img), self.person)
        w.is_decoy = lambda *args: False
        w.governor_ok = lambda: False
        self.assertEqual(w.routine_detections(self.img), self.person)
        w.governor_ok = lambda: True
        w.setting = lambda k, default: False
        self.assertEqual(w.routine_detections(self.img), self.person)
        self.assertEqual(w.verifier.prob.call_count, 3)


if __name__ == "__main__":
    unittest.main()
