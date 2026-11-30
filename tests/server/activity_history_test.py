"""Historical activity uses retained detections without rewriting original evidence."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[2]
os.environ.setdefault('PETCAM_SITE_ENV',str(ROOT/'config/site.env.example'))
sys.path.insert(0,str(ROOT/'server'))
import app

class ActivityHistory(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/'data.db')
        self.con=sqlite3.connect(self.path)
        self.con.executescript('CREATE TABLE minute(ts INTEGER PRIMARY KEY,n INT,present INT,moving INT,person INT,motion REAL,noise_db REAL,sounds INT,snap TEXT); CREATE TABLE obs(ts REAL,score REAL,moving INT); CREATE TABLE events(id INT,ts REAL,kind TEXT,detail TEXT,clip TEXT,thumb TEXT,label TEXT);')
        self.addCleanup(self.con.close)
        self.patch=patch.object(app,'DB_PATH',self.path);self.patch.start();self.addCleanup(self.patch.stop)
        self.bounds=patch.object(app,'day_bounds',return_value=('2026-01-01',0,86400));self.bounds.start();self.addCleanup(self.bounds.stop)
    def minute(self,t,present=2,moving=0):
        self.con.execute('INSERT INTO minute VALUES (?,2,?,?,0,0,NULL,0,NULL)',(t,present,moving));self.con.commit()
    def test_absent_debounce_is_removed_only_when_complete_observations_survive(self):
        self.minute(60);self.minute(120)
        self.con.executemany('INSERT INTO obs VALUES (?,0,0)',[(61,),(64,),(121,) ]);self.con.commit()
        r=app.day_report()
        self.assertEqual(r['visible_min'],1)
        self.assertEqual(self.con.execute('SELECT sum(present) FROM minute').fetchone()[0],4)
        self.assertEqual(app.day_metrics('2026-01-01')['visible'],1)
    def test_missing_minutes_do_not_extend_a_rest(self):
        for t in (60,120,600):self.minute(t)
        self.assertEqual(app.day_report()['longest_rest_min'],2)
        self.assertEqual(app.day_metrics('2026-01-01')['longest_rest'],2)

    def test_unusable_clip_is_explained_without_rewriting_its_original_pointer(self):
        self.con.execute("INSERT INTO events VALUES(1,100,'barking',?, 'original.mp4',NULL,NULL)",
                         ('{"clip_warning":"Only partial video was recorded; original retained."}',))
        self.con.commit()
        event=app.day_report()['events'][0]
        self.assertIsNone(event['clip'])
        self.assertIn('partial video',event['clip_warning'])
        self.assertEqual(self.con.execute('SELECT clip FROM events').fetchone()[0],'original.mp4')

    def test_playable_video_with_partial_audio_keeps_play_link_and_warning(self):
        self.con.execute("INSERT INTO events VALUES(1,100,'barking',?, 'valid.mp4',NULL,NULL)",
                         ('{"clip_warning":"Audio is incomplete.","clip_unusable":false}',))
        self.con.commit()
        event=app.day_report()['events'][0]
        self.assertEqual(event['clip'],'/media/clips/valid.mp4')
        self.assertEqual(event['clip_warning'],'Audio is incomplete.')


class DiaryCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / 'state'
        self.state.mkdir()
        self.db = str(self.state / 'petcam.db')
        self.con = sqlite3.connect(self.db)
        self.con.executescript(
            'CREATE TABLE minute(ts INTEGER PRIMARY KEY,n INT,present INT,moving INT,person INT,motion REAL,noise_db REAL,sounds INT,snap TEXT);'
            'CREATE TABLE obs(ts REAL,score REAL,moving INT);'
            'CREATE TABLE events(id INTEGER PRIMARY KEY,ts REAL,kind TEXT,detail TEXT,clip TEXT,thumb TEXT,label TEXT);'
        )
        self.addCleanup(self.con.close)
        app._diary_mem.clear()
        p1 = patch.object(app, 'DB_PATH', self.db)
        p2 = patch.object(app, 'STATE_DIR', str(self.state))
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def test_diary_caches_completed_days_and_invalidates_on_change(self):
        d1, s1, _ = app.day_bounds('2026-01-01')
        d2, s2, _ = app.day_bounds('2026-01-02')
        today_str, st, _ = app.day_bounds(None)
        self.con.execute('INSERT INTO minute VALUES (?,2,2,0,0,0,NULL,0,NULL)', (int(s1) + 60,))
        self.con.execute('INSERT INTO minute VALUES (?,2,2,2,0,0,NULL,0,NULL)', (int(s2) + 60,))
        self.con.execute('INSERT INTO minute VALUES (?,2,0,0,0,0,NULL,0,NULL)', (int(st) + 60,))
        self.con.execute('INSERT INTO obs VALUES (?,0.9,1)', (int(s1) + 65,))
        self.con.execute('INSERT INTO obs VALUES (?,0.9,1)', (int(s1) + 68,))
        self.con.execute("INSERT INTO events(ts,kind,detail,thumb) VALUES(?,'active','{}','t.jpg')", (s1 + 100,))
        self.con.commit()

        first = app.diary(limit=60)
        self.assertEqual([r['day'] for r in first], [today_str, d2, d1])
        self.assertTrue((self.state / 'diary_cache.json').exists())

        # Remove obs rows for d1: completed past day should come from cache with identical result.
        self.con.execute('DELETE FROM obs WHERE ts < ?', (s2,))
        self.con.commit()
        second = app.diary(limit=60)
        self.assertEqual(second, first)

        # Adding an event to d1 invalidates its cached entry.
        self.con.execute("INSERT INTO events(ts,kind,detail) VALUES(?,'barking','{}')", (s1 + 200,))
        self.con.commit()
        third = app.diary(limit=60)
        d1_row = next(r for r in third if r['day'] == d1)
        self.assertEqual(d1_row['barks'], 1)
        self.assertEqual(d1_row['events'], 2)

        # Changing TZ invalidates both memory and disk cache so wrong-TZ boundaries are never served.
        prev_tz = os.environ.get('TZ')
        try:
            with patch.dict(os.environ, {'TZ': 'Pacific/Honolulu'}):
                loaded = app._load_diary_cache()
                self.assertEqual(loaded, {})
            doc = json.loads((self.state / 'diary_cache.json').read_text())
            self.assertEqual(doc.get('tz'), prev_tz or '')
        finally:
            if prev_tz is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = prev_tz


if __name__=='__main__':unittest.main()
