"""Safe recovery when the driver's zero and the calibrated room view disagree."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import app  # noqa: E402


class PanAlignmentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(app, "STATE_DIR", str(self.tmp)))
        self.enterContext(patch.object(app, "MOVED_FILE", str(self.tmp/"moved")))
        self.enterContext(patch.dict(app._homing, until=0))
        self.enterContext(patch.dict(app._cam, cookie="test"))
        self.enterContext(patch.object(app, "_joystick", None))
        self.enterContext(patch.object(app, "privacy_status", return_value={"requested":False, "confirmed":True}))
        self.enterContext(patch.object(app, "privacy_requested", return_value=False))
        self.enterContext(patch.object(app, "limits", return_value=(3700, 1000)))
        self.enterContext(patch.object(app, "start_pose", return_value=(1850, 500)))
        self.status = self.enterContext(patch.object(app, "motor_status", return_value=("0", 0, 510)))
        self.motor = self.enterContext(patch.object(app, "motor_cmd"))
        self.login = self.enterContext(patch.object(app, "cam_login"))
        self.cgi = self.enterContext(patch.object(app.urllib.request, "urlopen"))
        self.cgi.return_value.read.return_value = b'{"code":200,"result":"success"}'
        self.enterContext(patch.object(app.time, "sleep", return_value=None))
        self.enterContext(patch.object(app.threading.Thread, "start"))
        (self.tmp/"live.json").write_text('{"status":"ok"}')
        self.path = self.tmp/"pan-alignment.json"
        self.path.write_text('{"state":"mismatch"}')

    def run_calibration(self):
        # Run only the one-shot calibration synchronously, never the joystick loop.
        with patch.object(app.threading.Thread, "start", lambda thread: thread.run()):
            app.recalibrate(clear=True)

    def test_live_route_respects_driver_zero_without_losing_the_diagnosis(self):
        # Match a full right push when the counter has reached zero.
        app.nudge(1, 0)
        js = app._joystick
        js.pending = [0, 0]
        js.send(-117, 0)
        reply = app.nudge(1, 0)
        self.assertEqual(reply.get("limit"), "right")
        self.assertEqual(reply.get("pan_alignment"), "mismatch")
        self.assertEqual(app.live_payload().get("pan_alignment"), "mismatch")
        self.motor.assert_not_called()
        self.cgi.assert_not_called()
        self.assertNotIn("limit", app.nudge(-1, 0))
        js.send(60, 0)
        self.motor.assert_called_once_with("g", 60, 0)
        self.assertEqual(app.pan_alignment(), "mismatch")

    def test_limit_must_describe_the_next_queued_move(self):
        js = app.Joystick()
        js.send(-117, 0)
        self.assertNotIn("limit", js.add(-117, 25))
        js.pending = [100, 0]
        self.assertNotIn("limit", js.add(-60, 0))
        self.motor.assert_not_called()

    def test_blocked_sender_keeps_one_fresh_tick_in_the_latest_direction(self):
        for _ in range(6):
            app.nudge(1, 0)
        js = app._joystick
        self.assertEqual(js.pending, [-117, 0])
        app.nudge(-1, 0)
        self.assertEqual(js.pending, [117, 0])
        app.nudge(0, 1)
        self.assertEqual(js.pending, [0, 68])

    def test_late_or_reversed_tick_is_dropped_after_camera_read(self):
        js = app.Joystick()
        self.status.return_value = ("0", 2100, 500)
        js.send(-117, 0, queued_at=app.time.monotonic() - 2)
        self.motor.assert_not_called()
        def reverse():
            js.add(117, 0)
            return "0", 2100, 500
        self.status.side_effect = reverse
        js.send(-117, 0, queued_at=app.time.monotonic())
        self.motor.assert_not_called()
        self.assertEqual(js.pending, [117, 0])

    def test_unfinished_or_ignored_pan_is_not_treated_as_completed(self):
        # A new command can replace an outstanding one, and a small command at
        # the edge can be ignored. Only the idle driver can confirm the base.
        js = app.Joystick()
        self.status.side_effect = [("0", 0, 500), ("1", 2, 500), ("0", 0, 500)]
        js.send(20, 0)
        js.send(-117, 0)
        self.assertIsNone(js.limit)
        js.send(-117, 0)
        self.assertEqual(js.limit, "right")
        self.motor.assert_called_once_with("g", 20, 0)

    def test_no_map_moves_or_unattended_sweeps(self):
        for fn, args in [(app.goto, (1000, 600)), (app.aim, (.5, 0, app.QUIET_SPEED)),
                         (app.request_find, ()), (app.recalibrate, ())]:
            with self.subTest(fn=fn.__name__), self.assertRaises(app.Busy):
                fn(*args)
        self.motor.assert_not_called()
        self.cgi.assert_not_called()
        self.assertFalse((self.tmp/"find_request").exists())
        self.assertEqual(app.pan_alignment(), "mismatch")

    def test_invalid_counter_does_not_start_a_sweep(self):
        self.path.unlink()
        with self.assertRaises(app.Busy):
            app._goto_locked(10, 10, (-1, 400))
        self.assertEqual(app.pan_alignment(), "mismatch")
        self.cgi.assert_not_called()
        self.motor.assert_not_called()

    def test_owner_must_check_actual_view_after_a_single_successful_reset(self):
        self.status.return_value = ("0", 1850, 500)
        self.status.side_effect = [("0",0,510),("1",500,510),("0",1850,500),("0",1850,500),("0",1850,500)]
        with self.assertRaises(app.Busy):
            app.recalibrate(confirm_home=True)
        self.run_calibration()
        self.login.assert_called_once()
        self.assertEqual(app.pan_alignment(), "verify")
        self.assertFalse(app.read_live()["calibrating"])
        with self.assertRaises(app.Busy):
            self.run_calibration()
        self.cgi.assert_called_once()
        app.recalibrate(confirm_home=True)
        self.assertIsNone(app.pan_alignment())
        self.motor.assert_not_called()
        self.assertNotIn("pan_alignment", app.live_payload())

    def test_failed_reply_and_wrong_home_never_rearm_automation(self):
        for reply in (b'{"error":{"code":412}}', b'{"result":"success","code":200}'):
            with self.subTest(reply=reply):
                self.path.write_text('{"state":"mismatch"}')
                self.cgi.return_value.read.return_value = reply
                self.run_calibration()
                self.assertEqual(app.pan_alignment(), "failed")
                with self.assertRaises(app.Busy):
                    app.recalibrate(confirm_home=True)
        self.assertEqual(self.cgi.call_count, 2)
        self.motor.assert_not_called()

    def test_failed_status_code_cannot_validate_an_already_centered_counter(self):
        self.status.return_value = ("0", 1850, 500)
        self.cgi.return_value.read.return_value = b'{"code":503,"result":"success"}'
        self.run_calibration()
        self.cgi.assert_called_once()
        self.assertEqual(app.pan_alignment(), "failed")

    def test_persistent_interlock_and_pause(self):
        self.path.write_text(json.dumps({"state":"checking","until":app.time.time()+30}))
        with self.assertRaises(app.Busy):
            app.nudge(-1, 0)
        with self.assertRaises(app.Busy):
            app.goto(1420, 500)
        self.path.write_text('{"state":"checking","until":1}')
        self.assertEqual(app.pan_alignment(), "failed")
        self.path.write_text('{')
        self.assertEqual(app.pan_alignment(), "failed")
        with patch.object(app, "privacy_status", return_value={"requested":True}), \
                patch.object(app, "privacy_requested", return_value=True):
            self.assertIsNone(app.read_live().get("pan_alignment"))
            with self.assertRaises(app.Busy):
                self.run_calibration()
        self.cgi.assert_not_called()
        self.motor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
