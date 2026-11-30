"""video_start measures visible startup per start, with stages and retries (goal video_start).

Runs the app's real live-player JavaScript with fake browser objects and a fake clock:
a start hidden for 10 s and then shown must not report 10 s as startup, a visible start
with one retry reports its full time and the retry, and foreground resumes are their own
kind. Then the server summary lists hidden starts apart and drops nothing.
  python3 tests/server/video_start_visibility_test.py
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault('PETCAM_CONFIG', str(ROOT / 'config/site.env.example'))
sys.path.insert(0, str(ROOT / 'server'))
import startupmetrics as startup  # noqa: E402

HTML = ROOT / 'server/index.html'
NOW = 2000000000.0


def player(scenario, source=None):
    src = source or HTML.read_text()
    section = src[src.index('let pc = null'):src.index('function showSound(')]
    code = r'''
let now = 100000, intervals = [], timers = [], events = [];
Date.now = () => now;
const performance = { now: () => now - 100000 };
const video = { currentTime: 0, srcObject: null, play: () => Promise.resolve() };
const connection = { textContent: "", classList: { add() {}, remove() {} } };
const $ = (id) => id === "live" ? video : connection;
const document = { hidden: false };
const location = { href: "https://camera.invalid/" };
const track = (name, detail, ms) => events.push({ name, detail: detail || {}, ms });
const setInterval = (fn) => { intervals.push(fn); return intervals.length; };
const setTimeout = (fn, ms) => { timers.push({fn, ms, live:true}); return timers.length; };
const clearTimeout = (id) => { if (timers[id-1]) timers[id-1].live = false; };
const fetch = async (url, options = {}) => {
  if (options.method === "DELETE") return {};
  return {status:201, headers:{get:() => "/cam/whep/1"}, text:async () => "answer"};
};
const peers = [];
class RTCPeerConnection {
  constructor() { this.connectionState = "new"; this.iceGatheringState = "complete"; peers.push(this); }
  addTransceiver() {}
  async createOffer() { return {sdp:"offer"}; }
  async setLocalDescription(desc) { this.localDescription = desc; }
  async setRemoteDescription(desc) { this.connectionState = "connected"; this.onconnectionstatechange(); }
  close() { this.connectionState = "closed"; this.onconnectionstatechange?.(); }
}
''' + section + r'''
// Code from before per-start timing had no helpers: its visibility handler called pauseLive() and startLive().
if (typeof liveHidden !== "function") var liveHidden = () => pauseLive();
if (typeof liveShown !== "function") var liveShown = () => startLive();
privacyBlocksLive = false;
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
const tick = (ms) => { now += ms; intervals.forEach(fn => fn()); };
const runTimer = async () => { const t = timers.filter(t => t.live).pop(); t.live = false; await t.fn(); await flush(); };
const frames = () => events.filter(e => e.name === "live_first_frame");
(async () => {
''' + scenario + r'''
})().catch(e => { console.error(e.stack); process.exit(1); });
'''
    result = subprocess.run(['node', '-e', code], capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class ClientStartTest(unittest.TestCase):
    def test_start_hidden_ten_seconds_then_visible_is_not_ten_seconds_of_startup(self):
        # The page opens in a background tab (hidden from navigation start), is shown 10 s later,
        # and the first frame plays 0.8 s after that.
        r = player('''document.hidden = true; await startLive(); await flush();
now += 10000; document.hidden = false; liveShown(); await flush();
now += 800; video.onplaying();
console.log(JSON.stringify(frames()));''')
        self.assertEqual(len(r), 1)
        d = r[0]['detail']
        self.assertEqual(d['open_ms'], 800, 'hidden time was reported as startup')
        self.assertEqual(d['k'], 'load')
        self.assertEqual((d['hid'], d['raw_ms'], d['vis']), (10000, 10800, False))
        self.assertEqual(d['retries'], 0, 'returning to the foreground is not a retry')

    def test_start_hidden_midway_keeps_the_visible_parts(self):
        r = player('''await startLive(); await flush();
now += 1000; document.hidden = true; liveHidden();
now += 10000; document.hidden = false; liveShown(); await flush();
now += 500; video.onplaying();
console.log(JSON.stringify(frames()));''')
        d = r[0]['detail']
        self.assertEqual((d['k'], d['open_ms'], d['hid'], d['vis']), ('load', 1500, 10000, False))

    def test_visible_start_with_one_retry_reports_full_time_and_retry_count(self):
        r = player('''await startLive(); await flush();
now += 1000; peers[0].connectionState = "failed"; peers[0].onconnectionstatechange();
now += 2500; await runTimer();
now += 500; video.onplaying();
console.log(JSON.stringify(frames()));''')
        d = r[0]['detail']
        self.assertEqual(d['open_ms'], 4000, 'a visible slow start must keep its full time')
        self.assertEqual(d.get('retries'), 1, 'the retry was not counted')
        self.assertEqual((d['tries'], d['hid'], d['away'], d['vis']), (2, 0, 0, True))
        self.assertEqual(d['rt'], [[1000, 'fail']])
        self.assertEqual(d['req1'], 0)
        self.assertEqual(d['st']['req'], 3500, 'stages describe the attempt that played')
        self.assertEqual(d['st']['play'], 4000)
        for stage in ('ice', 'whep', 'ans', 'conn'):
            self.assertIn(stage, d['st'])
        self.assertEqual(r[0]['ms'], 500, 'ms stays the connection-only time of the last attempt')

    def test_startup_timeout_counts_as_a_retry(self):
        r = player('''await startLive(); await flush();   // connected, but no picture
tick(16000); await flush();
now += 700; video.onplaying();
console.log(JSON.stringify(frames()));''')
        d = r[0]['detail']
        self.assertEqual((d['retries'], d['to'], d['open_ms']), (1, 1, 16700))
        self.assertEqual(d['rt'][0][1], 'timeout')

    def test_foreground_resume_is_its_own_kind_not_a_page_load(self):
        r = player('''await startLive(); await flush(); now += 900; video.onplaying();
now += 60000; document.hidden = true; liveHidden();
now += 300000; document.hidden = false; liveShown(); await flush();
now += 1200; video.onplaying();
console.log(JSON.stringify(frames()));''')
        self.assertEqual([e['detail']['k'] for e in r], ['load', 'resume'])
        resume = r[1]['detail']
        self.assertNotIn('open_ms', resume, 'a resume must not become a page-open sample')
        self.assertEqual((resume['start_ms'], resume['hid'], resume['vis']), (1200, 0, True))

    def test_reconnect_after_playing_and_other_tab_time(self):
        r = player('''await startLive(); await flush(); now += 900; video.onplaying();
now += 5000; peers[0].connectionState = "failed"; peers[0].onconnectionstatechange();
now += 2500; await runTimer(); now += 400; video.onplaying();
console.log(JSON.stringify(frames()));''')
        self.assertEqual([e['detail']['k'] for e in r], ['load', 're'])
        r = player('''await startLive(); now += 200; liveTabOpen = false; startSync(); pauseLive();
now += 30000; liveTabOpen = true; startSync(); await startLive(); await flush();
now += 600; video.onplaying();
console.log(JSON.stringify(frames()));''')
        d = r[0]['detail']
        self.assertEqual((d['open_ms'], d['away'], d['hid'], d['vis']), (800, 30000, 0, True))

    def test_privacy_pause_is_left_out_and_resume_is_its_own_kind(self):
        r = player('''await startLive(); await flush(); now += 500;
privacyBlocksLive = true; livePrivacy(true); pauseLive();
now += 20000; privacyBlocksLive = false; livePrivacy(false); await startLive(); await flush();
now += 300; video.onplaying();
now += 5000; privacyBlocksLive = true; livePrivacy(true); pauseLive();
now += 9000; privacyBlocksLive = false; livePrivacy(false); await startLive(); await flush();
now += 700; video.onplaying();
console.log(JSON.stringify(frames()));''')
        first, second = r[0]['detail'], r[1]['detail']
        self.assertEqual((first['k'], first['open_ms'], first['away'], first['hid']), ('load', 800, 20000, 0))
        self.assertEqual((second['k'], second['start_ms']), ('privacy', 700))
        self.assertNotIn('open_ms', second)

    def test_detail_fits_the_server_limit_with_many_retries(self):
        r = player('''await startLive(); await flush();
for (let i = 0; i < 9; i++) { now += 1000; const p = peers[peers.length-1]; p.connectionState = "failed"; p.onconnectionstatechange(); now += 2500; await runTimer(); }
now += 123456; video.onplaying();
console.log(JSON.stringify(frames()));''')
        d = r[0]['detail']
        self.assertEqual((d['retries'], len(d['rt'])), (9, 4))
        self.assertLess(len(json.dumps(dict(d, s='abcdef'), separators=(',', ':'))), 600)

    # Report 2026-11-20: connected, picture ready (readyState 4), but paused at 0 s because play() was refused.
    # The start timeout used to replace the working connection every 15 s; now play() is retried instead.
    REFUSED = '''let refuse = true, plays = 0;
video.readyState = 4; video.paused = true;
video.play = () => { plays++; if (refuse) return Promise.reject(Object.assign(new Error("x"), {name: "NotAllowedError"})); video.paused = false; return Promise.resolve(); };
await startLive(); await flush(); video.srcObject = null; peers[0].ontrack({streams: [{}]}); await flush();
'''

    def test_paused_ready_video_is_replayed_not_reconnected(self):
        r = player(self.REFUSED + '''for (let i = 0; i < 10; i++) { tick(2000); await flush(); }   // 20 s, refused throughout
const before = {peers: peers.length, plays, text: connection.textContent};
refuse = false; tick(2000); await flush(); now += 100; video.onplaying();
console.log(JSON.stringify({before, peers: peers.length, refused: events.filter(e => e.name === "live_play_refused").length,
  timeouts: events.filter(e => e.name === "live_start_timeout").length, frames: frames()}));''')
        self.assertEqual(r['before']['peers'], 1, 'a connected, ready, paused video was torn down and reconnected')
        self.assertGreaterEqual(r['before']['plays'], 10, 'play() was not retried on the checks')
        self.assertEqual(r['before']['text'], 'Tap to start the video')
        self.assertEqual((r['peers'], r['timeouts'], r['refused']), (1, 0, 1), 'refusal is logged once per start')
        self.assertEqual(r['frames'][0]['detail']['retries'], 0)

    def test_paused_ready_wait_is_bounded(self):
        r = player(self.REFUSED + '''for (let i = 0; i < 32; i++) { tick(2000); await flush(); }   // 64 s
console.log(JSON.stringify({peers: peers.length, timeouts: events.filter(e => e.name === "live_start_timeout").map(e => e.detail)}));''')
        self.assertEqual(r['peers'], 2, 'after PAUSED_READY_MAX_MS it must reconnect as before')
        self.assertEqual(r['timeouts'], [{'paused': True}])

    def test_paused_ready_wait_off_restores_old_timeout(self):
        src = HTML.read_text()
        self.assertIn('const PAUSED_READY_MAX_MS = 60000;', src)
        r = player(self.REFUSED + '''for (let i = 0; i < 9; i++) { tick(2000); await flush(); }   // 18 s
console.log(JSON.stringify({peers: peers.length}));''', src.replace('const PAUSED_READY_MAX_MS = 60000;', 'const PAUSED_READY_MAX_MS = 0;'))
        self.assertEqual(r['peers'], 2)

    def test_flag_off_sends_the_old_fields(self):
        src = HTML.read_text()
        self.assertIn('const START_DETAIL = true;', src, 'the flag must default on')
        r = player('''document.hidden = true; await startLive(); await flush();
now += 10000; document.hidden = false; liveShown(); await flush(); now += 800; video.onplaying();
console.log(JSON.stringify(frames()));''', src.replace('const START_DETAIL = true;', 'const START_DETAIL = false;'))
        self.assertEqual(r[0]['detail'], {'open_ms': 10800})


def row(detail, ts=NOW, ms=10):
    return {'ts': ts, 'name': 'live_first_frame', 'ms': ms, 'detail': json.dumps(detail)}


class SummaryTest(unittest.TestCase):
    def rows(self):
        return [
            row({'open_ms': 17000}, NOW - 50),                                    # legacy, hidden time unknown
            row({'k': 'load', 'open_ms': 800, 'start_ms': 800, 'raw_ms': 10800, 'hid': 10000, 'away': 0,
                 'retries': 0, 'to': 0, 'st': {'req': 10000, 'play': 10800}}, NOW - 40),
            row({'k': 'load', 'open_ms': 4000, 'start_ms': 4000, 'raw_ms': 4000, 'hid': 0, 'away': 0,
                 'retries': 1, 'to': 0, 'st': {'req': 3500, 'play': 4000}}, NOW - 30),
            row({'k': 'resume', 'start_ms': 1200, 'raw_ms': 1200, 'hid': 0, 'away': 0, 'retries': 0}, NOW - 20),
            row({'k': 'resume', 'start_ms': 900, 'raw_ms': 6900, 'hid': 6000, 'away': 0, 'retries': 0}, NOW - 15),
            row({'k': 're'}, NOW - 10),
            {'ts': NOW, 'name': 'live_reconnect'},
        ]

    def test_hidden_starts_are_listed_apart_and_visible_time_is_the_sample(self):
        stats = startup.summarize(self.rows(), now=NOW)
        self.assertEqual(stats['n'], 3, 'only page loads (and legacy page loads) are page-open samples')
        self.assertEqual(stats['p50'], 4.0)
        self.assertEqual(stats['hidden_n'], 2)
        self.assertEqual(stats['hidden'], [[NOW - 40, 'load', 800, 10000], [NOW - 15, 'resume', 900, 6000]])
        self.assertEqual((stats['resume_n'], stats['retried_n'], stats['legacy_n']), (2, 1, 1))
        self.assertEqual(stats['kinds'], {'legacy': 1, 'load': 2, 'resume': 2, 're': 1})
        self.assertEqual(sum(stats['kinds'].values()), stats['connect_n'], 'every first frame is counted somewhere')

    def test_goal_sample_carries_the_counts_and_says_what_is_left_out(self):
        rows = self.rows() + [row({'k': 'load', 'open_ms': 700, 'start_ms': 700, 'hid': 0}, NOW - i) for i in range(1, 4)]
        metric = startup.goal_metric(startup.summarize(rows, now=NOW))
        stats = metric['detail']['stats']
        self.assertEqual((stats['hidden_n'], stats['resume_n'], stats['retried_n'], stats['legacy_n']), (2, 2, 1, 1))
        summary = metric['detail']['summary']
        self.assertIn('2 starts had hidden time', summary)
        self.assertIn('1 starts needed a retry (full time kept)', summary)
        self.assertIn('1 legacy page-open samples', summary)

    def test_per_start_table_has_every_start_with_stages(self):
        table = startup.start_table(self.rows(), now=NOW)
        self.assertEqual([r['kind'] for r in table], ['legacy', 'load', 'load', 'resume', 'resume', 're'])
        self.assertIsNone(table[0]['hidden_ms'], 'legacy hidden time is unknown, not zero')
        self.assertEqual((table[1]['hidden_ms'], table[1]['req'], table[1]['play']), (10000, 10000, 10800))
        self.assertEqual(table[2]['retries'], 1)


if __name__ == '__main__':
    unittest.main()
