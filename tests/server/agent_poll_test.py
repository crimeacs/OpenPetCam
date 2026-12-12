"""An idle poll must cost a bounded number of remote processes even with weeks of reports."""
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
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


class NightlyMetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.qa = Path(tmp) / 'qa_last.json'
        self.lessons = Path(tmp) / 'lessons.md'
        (Path(tmp) / 'goals.json').write_text('{"goals":[]}')
        self.enterContext(patch.multiple(sa, RUN=tmp, AGENT=tmp, ARCHIVE=str(Path(tmp) / 'archive.jsonl'), SITE={}))
        self.remote = self.enterContext(patch.object(sa, 'adb'))
        self.enterContext(patch.object(sa, 'shadow_step'))
        self.enterContext(patch.object(sa, 'log'))
        self.enterContext(patch.object(sa.subprocess, 'run', side_effect=self.run_command))
        self.qa_calls = 0
        self.qa_result = subprocess.CompletedProcess([], 0, '[{"name":"stream","status":"PASS"}]')

    def run_command(self, cmd, **kw):
        if '--json' in cmd:
            self.qa_calls += 1
            if isinstance(self.qa_result, Exception):
                raise self.qa_result
            return self.qa_result
        return subprocess.CompletedProcess(cmd, 0, '{}')

    def collect_at(self, hour, minute):
        stamp = datetime(2026, 1, 10, hour, minute).timestamp()
        localtime = time.localtime
        with patch.object(sa.time, 'time', return_value=stamp), \
                patch.object(sa.time, 'localtime', side_effect=lambda t=None: localtime(stamp if t is None else t)):
            rows = sa.metrics()
        return {r['goal']: r for r in rows}

    def test_two_nightly_ticks_run_once_but_collect_metrics_twice(self):
        self.collect_at(3, 10)
        stamp = datetime(2026, 1, 10, 3, 10).timestamp()
        for p in [self.qa, self.lessons]:
            os.utime(p, (stamp, stamp))
        rows = self.collect_at(3, 40)
        self.assertEqual(self.qa_calls, 1)
        commands = [call.args[0] for call in self.remote.call_args_list]
        self.assertEqual(commands.count('log'), 1)  # nightly lessons
        self.assertEqual(commands.count('metric'), 2)
        self.assertEqual(rows['qa']['observed_at'], stamp)

    def test_stale_cache_survives_bad_output_and_timeout_then_retries(self):
        old = datetime(2026, 1, 9, 3).timestamp()
        previous = '[{"name":"old","status":"PASS"}]'
        self.qa.write_text(previous)
        os.utime(self.qa, (old, old))
        for failure in [subprocess.CompletedProcess([], 0, '{}'), subprocess.TimeoutExpired('qa.py', 900)]:
            self.qa_result = failure
            self.assertEqual(self.collect_at(12, 0)['qa']['observed_at'], old)
            self.assertEqual(self.qa.read_text(), previous)
        self.qa_result = subprocess.CompletedProcess([], 1, '[{"name":"stream","status":"FAIL"}]')
        self.assertEqual(self.collect_at(12, 30)['qa']['value'], 1)
        self.assertEqual(self.qa_calls, 3)

    def test_failed_cache_swap_retains_prior_evidence_and_cleans_up(self):
        old = datetime(2026, 1, 9, 3).timestamp()
        self.qa.write_text('[{"name":"old","status":"FAIL"}]')
        os.utime(self.qa, (old, old))
        self.lessons.touch()
        files = set(self.qa.parent.iterdir())
        with patch.object(sa.os, 'replace', side_effect=OSError('write interrupted')):
            rows = self.collect_at(12, 0)
        self.assertEqual(rows['qa']['value'], 1)
        self.assertEqual(rows['qa']['observed_at'], old)
        self.assertEqual(set(self.qa.parent.iterdir()), files)

    def test_previous_night_refreshes_even_if_less_than_26_hours_old(self):
        old = datetime(2026, 1, 9, 3, 40).timestamp()
        for p in [self.qa, self.lessons]:
            p.write_text('[{"name":"old","status":"PASS"}]')
            os.utime(p, (old, old))
        self.collect_at(2, 40)
        self.assertEqual(self.qa_calls, 0)
        self.collect_at(3, 10)
        self.assertEqual(self.qa_calls, 1)
        self.assertIn('Lessons', self.lessons.read_text())


if __name__ == '__main__':
    unittest.main()
