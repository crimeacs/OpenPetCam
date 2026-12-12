"""Exercise the public test command without recursively running the suite."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class OfflineRunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'tools').mkdir()
        for script in ('run_tests.sh', 'run_tests.py'):
            shutil.copy(ROOT / 'tools' / script, self.root / 'tools')
        for suite in ('server', 'sim', 'onserver'):
            (self.root / 'tests' / suite).mkdir(parents=True)
        self.probe = 'tests/server/new_test.py'
        (self.root / self.probe).write_text(
            'import os, pathlib\n'
            'for key in ("PETCAM_CONFIG", "PETCAM_SITE_ENV"):\n'
            '    assert os.environ[key] == "config/site.env.example"\n'
            'pathlib.Path("ran").touch()\n')
        for path in ('tests/onserver/privacy_test.py', 'tests/sim/ppo_server_parity_test.py'):
            (self.root / path).write_text('raise AssertionError("outside the offline suite")\n')

    def run_cli(self, *args, **env):
        return subprocess.run([self.root / 'tools/run_tests.sh', *args], cwd=self.root / 'tools',
                              env=dict(os.environ, PETCAM_CONFIG='private', PETCAM_SITE_ENV='private', **env),
                              capture_output=True, text=True, timeout=15)

    def test_list_discovers_new_tests_without_execution(self):
        result = self.run_cli('--list')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.probe, result.stdout.splitlines())
        self.assertNotIn('onserver', result.stdout)
        self.assertNotIn('ppo_server_parity', result.stdout)
        self.assertFalse((self.root / 'ran').exists())

    def test_runs_top_level_assertions_from_root_with_only_sample_settings(self):
        result = self.run_cli(self.probe)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'ran').exists())
        (self.root / self.probe).write_text('assert False, "regression reproduced"\n')
        result = self.run_cli(self.probe)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('regression reproduced', result.stdout + result.stderr)

    def test_validate_all_selections_before_running_anything(self):
        (self.root / 'tests/server/linked_test.py').symlink_to('../onserver/privacy_test.py')
        for path in ('tests/server/typo_test.py', 'tests/onserver/privacy_test.py',
                     'tests/server/linked_test.py', 'tests/sim/ppo_server_parity_test.py'):
            with self.subTest(path=path):
                self.assertNotEqual(self.run_cli(self.probe, path).returncode, 0)
                self.assertFalse((self.root / 'ran').exists())

    def test_incomplete_checkout_cannot_claim_a_full_run(self):
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('incomplete offline suite', result.stderr)

    def test_reject_disabled_assertions(self):
        result = self.run_cli(self.probe, PYTHONOPTIMIZE='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('PYTHONOPTIMIZE', result.stderr)


if __name__ == '__main__':
    unittest.main()
