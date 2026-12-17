"""A person's moves must not inherit the quiet speed of automatic moves.

Report 20261110-135146: the owner pushed the joystick 14 times in 4 s and the picture kept turning for about 6 s
after they let go. `motors -s` sets the driver's speed until changed, and joystick moves were sent without one, so
after a search moved at QUIET_SPEED (250 steps/s) the joystick ran at that speed too, instead of 900.

No camera, network or service is touched: the camera shell is replaced by a recorder.
"""
import os
from pathlib import Path
import re
import sys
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


class StickyDriver:
    """The camera's `motors` tool: -s changes the driver's speed for every later move."""
    def __init__(self):
        self.speed = 900
        self.moves = []          # (command, speed the move actually ran at)

    def run(self, cmd, timeout=5.0):
        m = re.search(r"-s (\d+)", cmd)
        if m:
            self.speed = int(m.group(1))
        if " -d g" in cmd:
            self.moves.append((cmd, self.speed))
        return ""


class JoystickSpeedTest(unittest.TestCase):
    def setUp(self):
        self.drv = StickyDriver()
        for p in (patch.object(app._camsh, "run", self.drv.run), patch.object(app, "require_camera_active", lambda: None)):
            p.start()
            self.addCleanup(p.stop)

    def test_person_move_after_quiet_move_runs_at_person_speed(self):
        app.motor_cmd("g", 300, 0, app.QUIET_SPEED)      # a search or Follow move
        app.motor_cmd("g", -117, 0)                      # the joystick (Joystick.send passes no speed)
        self.assertEqual(self.drv.moves[0][1], app.QUIET_SPEED)
        self.assertEqual(self.drv.moves[1][1], app.PERSON_SPEED, self.drv.moves)

    def test_quiet_moves_stay_quiet_and_speed_is_capped(self):
        app.motor_cmd("g", -117, 0)
        app.motor_cmd("g", 300, 0, app.QUIET_SPEED)
        app.motor_cmd("g", 10, 0, 5000)                  # out of range: capped
        app.motor_cmd("g", 10, 0, 10)
        self.assertEqual([s for _, s in self.drv.moves], [900, app.QUIET_SPEED, app.PERSON_SPEED, app.QUIET_SPEED])

    def test_stop_sends_no_speed(self):
        app.motor_cmd("s")
        self.assertEqual(self.drv.moves, [])

    def test_explicit_driver_rejection_does_not_advance_joystick(self):
        with patch.object(app._camsh, "run", side_effect=app.CameraUnavailable), \
                patch.object(app, "cam_get", return_value={"success": False}) as cgi:
            with self.assertRaises(RuntimeError):
                app.motor_cmd("g", 117, 0)
            cgi.assert_called_once()


if __name__ == "__main__":
    unittest.main()
