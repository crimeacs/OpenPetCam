"""Run the installer service-management fragments against a recording systemctl stub."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

INSTALL = (Path(__file__).resolve().parents[2] / "server/install.sh").read_text()


class InstallCpuTests(unittest.TestCase):
    def render_relay(self, setting):
        with tempfile.TemporaryDirectory() as d:
            unit = Path(d) / "mediamtx.service"
            body = INSTALL[INSTALL.index("cat > /etc/systemd/system/mediamtx.service"):].split("\nUNIT\n", 1)[0]
            body = body.replace("/etc/systemd/system/mediamtx.service", str(unit)) + "\nUNIT\n"
            env = {"PATH": os.environ["PATH"]}
            if setting is not None:
                env["MEDIAMTX_SINGLE_CORE"] = setting
            subprocess.run(["bash", "-eu", "-c", body], env=env, check=True)
            return unit.read_text()

    def test_only_explicit_single_core_mode_changes_relay_parallelism(self):
        original = self.render_relay(None)
        self.assertNotIn("GOMAXPROCS", original)
        self.assertIn("EnvironmentFile=/etc/petcam/camera.env", original)
        for setting in ("0", "false", "1\nOther=unsafe"):
            self.assertEqual(self.render_relay(setting), original)
        enabled = self.render_relay("1")
        self.assertIn("\nEnvironment=GOMAXPROCS=1\n", enabled)
        self.assertEqual(enabled.replace("Environment=GOMAXPROCS=1", ""), original)

    def test_only_one_manager_reload_for_an_existing_install(self):
        retire = INSTALL[INSTALL.index("for unit in fwupd.service"):INSTALL.index("rm -f /etc/apt/apt.conf.d")]
        finish = INSTALL[INSTALL.index("# One manager reload"):]
        stub = 'systemctl() { echo "$*" >&3; }\ncaddy() { :; }\nsleep() { :; }\nexec 3>&1\n'
        result = subprocess.run(["bash", "-eu", "-c", stub + retire + "\n" + finish],
                                capture_output=True, text=True, check=True)
        calls = [line.split() for line in result.stdout.splitlines()]
        self.assertEqual(calls.count(["daemon-reload"]), 1)
        for args in calls:
            if set(args) & {"disable", "enable", "mask"}:
                self.assertIn("--no-reload", args)
        for service in ("petcam-alert.timer", "petcam-update.timer", "mediamtx", "petcam-watch", "petcam-app"):
            self.assertTrue(any(service in args and "enable" in args for args in calls), service)
            self.assertTrue(any(service in args and set(args) & {"start", "restart", "--now"} for args in calls), service)
        enable = next(i for i, args in enumerate(calls) if "enable" in args)
        reload_at = calls.index(["daemon-reload"])
        restart = calls.index(["restart", "mediamtx", "petcam-app", "petcam-watch"])
        self.assertLess(enable, reload_at)
        self.assertLess(reload_at, restart)
        self.assertLess(restart, calls.index(["start", "petcam-alert.timer", "petcam-update.timer"]))
        for service in ("mediamtx", "petcam-app", "caddy"):
            self.assertIn(["is-active", service], calls)
        self.assertIn(["reload", "caddy"], calls)


if __name__ == "__main__":
    unittest.main()
