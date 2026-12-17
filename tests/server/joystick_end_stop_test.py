"""The joystick must not go dead because its position estimate is wrong.

Report 20261109-114915: the owner held "left" about 50 times in 13 s and the picture did not move. A search
was panning when the stick was first used; the joystick read the position mid-move, trusted that estimate
for up to 2 min, and once it said "at the left end stop" every push was clamped to zero and nothing was sent.

A fake camera stands in for the motors. No camera, network or service is touched.
"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault('PETCAM_SITE_ENV', str(ROOT / 'config/site.env.example'))
sys.path.insert(0, str(ROOT / 'server'))
for _name in ("numpy", "PIL", "PIL.Image"):      # app.py imports them; nothing here uses them
    try:
        __import__(_name)
    except ImportError:
        import types
        sys.modules[_name] = types.ModuleType(_name)
        if _name == "PIL.Image":
            sys.modules["PIL"].Image = sys.modules[_name]
import app  # noqa: E402

LEFT = int(round(1 * 0.16 * app.PAN_STEPS_PER_FRAME))   # one full-left tick: view left = x up


class FakeMotors:
    def __init__(self, x, y, status="0"):
        self.x, self.y, self.status = x, y, status
        self.cmds, self.reads = [], 0

    def motor_status(self):
        self.reads += 1
        return self.status, self.x, self.y

    def motor_cmd(self, d, x=0, y=0, speed=None):
        self.cmds.append((d, x, y))
        if d == "s":
            self.status = "0"            # stops where it is
        elif d == "g":
            self.x += x
            self.y += y * app.TILT_COMMAND_SIGN


class JoystickEndStopTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.moved = os.path.join(tmp.name, "moved_at")
        with open(self.moved, "w"):
            pass
        os.utime(self.moved, (1, 1))     # nothing else has moved the camera since long ago

    def run_with(self, cam, pos, ticks, sx=LEFT, sy=0):
        patches = [patch.object(app, "motor_status", cam.motor_status),
                   patch.object(app, "motor_cmd", cam.motor_cmd),
                   patch.object(app, "limits", lambda: (3700, 1000)),
                   patch.object(app, "recalibrate", lambda: self.fail("must not home")),
                   patch.object(app, "MOVED_FILE", self.moved)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # Drive the sender ourselves, including checks of what the next API tick returns.
        with patch.object(app.threading.Thread, "start"):
            js = app.Joystick()
        js.pos = pos
        js.pos_t = app.time.time() if pos else 0.0
        for _ in range(ticks):
            js.send(sx, sy)
        return js

    def test_stale_estimate_at_end_stop_does_not_swallow_pushes(self):
        # The estimate says the left end (3700); the head is really back at the corridor view (1154).
        cam = FakeMotors(1154, 616)
        self.run_with(cam, (3700, 616), ticks=10)
        moves = [c for c in cam.cmds if c[0] == "g"]
        self.assertTrue(moves, "10 left pushes sent no motor command at all")
        self.assertGreaterEqual(cam.x - 1154, 9 * LEFT, f"camera only got to {cam.x}")

    def test_really_at_end_stop_rechecks_rarely(self):
        # Pinned for real: nothing to send, and holding the stick must not hammer the camera with reads.
        cam = FakeMotors(3700, 616)
        self.run_with(cam, (3700, 616), ticks=12)
        self.assertEqual([c for c in cam.cmds if c[0] == "g"], [])
        self.assertLessEqual(cam.reads, 1, "at most one re-read per END_RECHECK while pinned")

    def test_busy_read_does_not_silence_next_push_for_two_seconds(self):
        # The driver's last step is still finishing and the estimate is ahead of it.
        cam = FakeMotors(2100, 500, status="1")
        js = self.run_with(cam, (3700, 500), ticks=1)
        self.assertFalse(js.add(LEFT, 0).get("limit"))
        cam.status = "0"
        with patch.object(app.time, "time", return_value=app.time.time() + 0.5):
            js.send(LEFT, 0)
        self.assertEqual(cam.x, 2100 + LEFT)
        self.assertFalse(js.add(LEFT, 0).get("limit"))

    def test_reports_only_confirmed_limit_in_requested_direction(self):
        for x, y, sx, sy, direction in [(0, 500, -LEFT, 0, "right"), (3700, 500, LEFT, 0, "left"),
                                        (1200, 40, 0, -60, "down"), (1200, 960, 0, 60, "up")]:
            with self.subTest(direction=direction):
                os.utime(self.moved, (1, 1))
                cam = FakeMotors(x, y)
                js = self.run_with(cam, None, ticks=3, sx=sx, sy=sy)
                self.assertEqual(js.add(sx, sy).get("limit"), direction)
                self.assertFalse(js.add(-sx, -sy).get("limit"))
                self.assertEqual(cam.cmds, [])
                self.assertEqual(cam.reads, 1)
                os.utime(self.moved, (js.pos_t + 1, js.pos_t + 1))
                self.assertFalse(js.add(sx, sy).get("limit"), "external move invalidates a limit")
                js.forget()
                self.assertFalse(js.add(sx, sy).get("limit"))

    def test_diagonal_can_slide_along_edge_without_repeated_reads(self):
        cam = FakeMotors(0, 500)
        js = self.run_with(cam, (0, 500), ticks=8, sx=-LEFT, sy=25)
        self.assertEqual((cam.x, cam.y), (0, 700))
        self.assertLessEqual(cam.reads, 1)
        self.assertFalse(js.add(-LEFT, 25).get("limit"))

    def test_manual_marker_is_separate_from_automatic_moves(self):
        cam = FakeMotors(1600, 500)
        js = self.run_with(cam, None, ticks=0)
        app._goto_locked(1650, 500, (1600, 500), app.QUIET_SPEED)
        self.assertFalse(os.path.exists(self.moved + ".manual"))
        js.send(LEFT, 0)
        self.assertTrue(os.path.exists(self.moved + ".manual"))
        os.unlink(self.moved + ".manual")
        app._goto_locked(1600, 500, (cam.x, cam.y))
        self.assertTrue(os.path.exists(self.moved + ".manual"))

    def test_stick_stops_another_move_and_steps_from_settled_position(self):
        # A search is panning the head (status busy). The stick stops it first, then steps from where it stopped.
        cam = FakeMotors(2400, 616, status="1")
        js = self.run_with(cam, None, ticks=1)
        self.assertEqual(cam.cmds[0][0], "s", f"commands: {cam.cmds}")
        self.assertEqual(cam.cmds[1], ("g", LEFT, 0))
        self.assertEqual(js.pos, (2400 + LEFT, 616))
        self.assertGreater(os.path.getmtime(self.moved), 1, "the search must see a person's move")

    def test_unsettled_read_is_not_trusted(self):
        # A stop can leave a few steps outstanding. Do not replace that movement.
        cam = FakeMotors(2400, 616, status="1")
        cam_cmd = cam.motor_cmd
        cam.motor_cmd = lambda d, x=0, y=0, speed=None: cam_cmd("g", x, y) if d == "g" else cam.cmds.append((d, x, y))
        with patch.object(app.Joystick, "SETTLE_MAX", 0.0):
            js = self.run_with(cam, None, ticks=1)
        self.assertIsNone(js.pos)
        self.assertEqual(cam.cmds, [("s", 0, 0)])


if __name__ == "__main__":
    unittest.main()
