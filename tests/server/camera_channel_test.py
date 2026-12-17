"""A stalled status read must not keep subsequent controls waiting on dead SSH."""
from contextlib import contextmanager
from io import StringIO
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import app  # noqa: E402


class CameraChannelTest(unittest.TestCase):
    def setUp(self):
        self.shell = app.CamShell()
        self.enterContext(patch.object(app, "_camsh", self.shell))
        self.enterContext(patch.object(app, "CAM_SSH_KEY", __file__))
        self.start = self.enterContext(patch.object(self.shell, "_start", side_effect=OSError("SSH down")))
        self.cgi = self.enterContext(patch.object(app, "cam_get", return_value={
            "message": {"status": "0", "xpos": 1234, "ypos": 500},
        }))

    def test_healthy_shell_reads_each_reply_once_without_cgi(self):
        stream = "".join('{"status":"0","xpos":%d,"ypos":400}\n' % x + self.shell.MARK + "0\n"
                         for x in (1000, 1100))
        self.shell.p = Mock(stdin=StringIO(), stdout=StringIO(stream))
        self.shell.p.poll.return_value = None
        self.assertEqual(app.motor_status(), ("0", 1000, 400))
        self.assertEqual(app.motor_status(), ("0", 1100, 400))
        self.start.assert_not_called()
        self.cgi.assert_not_called()

    def test_queued_read_observes_previous_failure_without_extending_cooldown(self):
        @contextmanager
        def queued():
            # A concurrent /api/state fails while the joystick waits for the channel.
            self.shell.down_until = 1025
            yield

        self.shell.lock = queued()
        with patch.object(app.time, "time", return_value=1000):
            self.assertEqual(app.motor_status(), ("0", 1234, 500))
        self.start.assert_not_called()
        self.assertEqual(self.shell.down_until, 1025)
        self.cgi.assert_called_once_with("/x/json-motor.cgi", {"d": "j"})

    def test_dispatched_move_never_repeats_after_an_ambiguous_reply(self):
        for reply in ("", self.shell.MARK + "1\n"):
            with self.subTest(reply=reply):
                self.shell.down_until = 0
                proc = self.shell.p = Mock(stdin=StringIO(), stdout=StringIO(reply))
                proc.poll.return_value = None
                with patch.object(app, "require_camera_active"), self.assertRaises(app.Busy):
                    app.motor_cmd("g", -117, 0)
                self.assertEqual(proc.stdin.getvalue().count("motors -d g"), 1)
                self.assertNotIn("; true", proc.stdin.getvalue())
                self.cgi.assert_not_called()

    def test_undispatched_move_can_use_cgi_once_and_errors_are_not_success(self):
        self.cgi.return_value = {"error": {"code": 412}}
        with patch.object(app, "require_camera_active"), self.assertRaises(RuntimeError):
            app.motor_cmd("g", -117, 0)
        self.cgi.assert_called_once_with("/x/json-motor.cgi", {"d": "g", "x": -117, "y": 0})

    def test_only_status_uses_short_ssh_wait_then_falls_back(self):
        for read, timeout in ((True, 1.5), (False, 5.0)):
            with self.subTest(read=read), patch.object(app.threading, "Thread") as thread:
                self.shell.down_until = 0
                proc = self.shell.p = Mock()
                proc.poll.return_value = None
                if read:
                    self.assertEqual(app.motor_status(), ("0", 1234, 500))
                    self.cgi.assert_called_once_with("/x/json-motor.cgi", {"d": "j"})
                else:
                    with self.assertRaises(TimeoutError):
                        self.shell.run("true")
                proc.kill.assert_called_once()
                thread.return_value.join.assert_called_once_with(timeout)

    def test_late_reader_cannot_consume_a_replacement_shells_reply(self):
        old = self.shell.p = Mock(stdout=StringIO(""))
        old.poll.return_value = None
        with patch.object(app.threading, "Thread") as thread:
            with self.assertRaises(TimeoutError):
                self.shell.run("true")
        old.kill.assert_called_once()
        reply = "fresh\n" + self.shell.MARK + "0\n"
        self.shell.p = Mock(stdout=StringIO(reply))
        thread.call_args.kwargs["target"]()  # original reader scheduled only now
        self.assertEqual(self.shell.p.stdout.read(), reply)


if __name__ == "__main__":
    unittest.main()
