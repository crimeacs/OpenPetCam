"""An idle poll must cost a bounded number of remote processes even with weeks of reports."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault('PETCAM_CONFIG', str(ROOT / 'config/site.env.example'))
sys.path[:0] = [str(ROOT / 'tools'), str(ROOT)]
import superagent as sa  # noqa: E402
from server import agentdb  # noqa: E402


class PollTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(agentdb.SCHEMA)
        self.rows = [{'id': f'20261101-{i:06d}', 'report': {'ts': 1},
                      'reply': {'status': 'answered', 'fix': {'status': 'failed_checks'}}} for i in range(42)]
        agentdb.cmd_metric(self.conn, {'metrics': [
            {'goal': f'measurement{i}', 'value': i, 'target': 0, 'ok': False} for i in range(6)]})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(sa, 'RUN', tmp.name))
        self.enterContext(patch.object(sa.ra, 'report_inventory', return_value=self.rows))
        self.enterContext(patch.object(sa, 'retry_queued'))
        self.enterContext(patch.object(sa, 'route', return_value=[]))
        self.enterContext(patch.object(sa, 'start_worker', return_value=False))
        self.enterContext(patch.object(sa, 'read', return_value='{}'))
        self.original_adb = sa.adb
        self.remote = self.enterContext(patch.object(sa, 'adb', side_effect=self.dispatch))

    def dispatch(self, cmd, value=None):
        return agentdb.COMMANDS[cmd](self.conn, value or {})

    def test_idle_tick_only_writes_heartbeat_and_bounds_remote_calls(self):
        sa.tick()
        pending = agentdb.cmd_pending(self.conn, {})
        self.assertEqual(len(pending), 7)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM triggers WHERE status='review'").fetchone()[0], 42)
        changed = self.conn.total_changes
        self.remote.reset_mock()
        sa.tick()
        self.assertLessEqual(self.remote.call_count, 4)
        self.assertEqual(self.conn.total_changes - changed, 1)
        self.assertEqual(agentdb.cmd_pending(self.conn, {}), pending)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM beats WHERE name='tick'").fetchone()[0], 1)
        with patch.object(sa, 'read', return_value='changed'):
            sa.tick()
        self.assertEqual(self.conn.execute("SELECT summary FROM threads WHERE id='steer'").fetchone()[0], 'changed')

    def test_failed_batch_is_atomic_and_retriable(self):
        first = {'source': 'test', 'dedupe': 'one', 'thread': 'goal:test'}
        with self.assertRaises(ValueError):
            self.dispatch('collect', {'triggers': [first, dict(first, status='bad')]})
        self.assertEqual(agentdb.cmd_pending(self.conn, {}), [])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM threads').fetchone()[0], 0)
        self.dispatch('collect', {'triggers': [first, first]})
        self.assertEqual(len(agentdb.cmd_pending(self.conn, {})), 1)

    def test_old_server_fallback_does_not_hide_transport_errors(self):
        def older(cmd, value=None):
            if cmd == 'collect':
                raise sa.UnknownCommand(cmd)
            return self.dispatch(cmd, value)
        self.remote.side_effect = older
        sa.tick()
        self.assertEqual(len(agentdb.cmd_pending(self.conn, {})), 7)
        self.assertEqual(agentdb.cmd_dashboard(self.conn, {})['review_queue'], 42)
        self.remote.side_effect = RuntimeError('offline')
        with self.assertRaisesRegex(RuntimeError, 'offline'):
            sa.tick()

    def test_only_explicit_command_rejection_selects_fallback(self):
        with patch.object(sa.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 2, '{"error": "commands: []"}', '')
            with self.assertRaises(sa.UnknownCommand):
                self.original_adb('collect')
            run.return_value = subprocess.CompletedProcess([], 2, '', 'ssh failed')
            with self.assertRaisesRegex(RuntimeError, 'ssh failed'):
                self.original_adb('collect')


if __name__ == '__main__':
    unittest.main()
