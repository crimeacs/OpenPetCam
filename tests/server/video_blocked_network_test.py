"""Drive the real player through failures before and after the WHEP answer."""
import unittest

from morning_connection_test import HTML, _run_live_js


BLOCKED = """
const connect = RTCPeerConnection.prototype.setRemoteDescription;
RTCPeerConnection.prototype.setRemoteDescription = async function () {
  this.connectionState = "connecting";
};
const state = (p, s) => { p.connectionState = s; p.onconnectionstatechange(); };
const pending = () => timers.filter(t => t.live);
const fail = () => { now += 5000; state(pc, "failed"); };
const retry = async () => {
  const t = pending()[0]; t.live = false; now += t.ms; await t.fn(); await flush();
};
await startLive();
"""
THREE = BLOCKED + """
fail(); await retry(); fail(); await retry(); fail();
"""
HEAD = HTML.read_text().split("<script>", 1)[1].split("</script>", 1)[0]
ACTIVE = HEAD.replace("{{INITIAL_PRIVACY_JS}}", '{"requested":false,"confirmed":true}')


class VideoRetryTest(unittest.TestCase):
    def test_server_errors_do_not_trigger_the_blocked_media_delay(self):
        r = _run_live_js("""
const good = fetch;
fetch = async () => ({status:503});
const waits = [];
for (let i = 0; i < 3; i++) {
  await startLive();
  const t = timers.find(t => t.live);
  waits.push(t.ms); now += t.ms;
}
fetch = good;
await timers.find(t => t.live).fn(); await flush();
console.log(JSON.stringify({waits, state:pc.connectionState}));
""")
        self.assertTrue(all(500 <= delay <= 5000 for delay in r["waits"]), r)
        self.assertEqual(r["state"], "connected")

    def test_retired_picture_cannot_complete_a_hung_replacement(self):
        r = _run_live_js("""
const v = $("live"), good = fetch;
await startLive(); pc.ontrack({streams:[{}]}); v.onplaying();
let signal;
fetch = (url, opts) => {
  if (opts.method !== "POST") return good(url, opts);
  signal = opts.signal; return new Promise(() => {});
};
startLive(); await flush();
const detached = !v.srcObject;
v.onplaying?.(); // late event from the last stream
fetch = good; tick(8000); await flush();
console.log(JSON.stringify({detached, aborted:!!signal?.aborted, attempts:peers.length,
  frames:events.filter(e => e.name === "live_first_frame").length}));
""")
        self.assertEqual(r, {"detached": True, "aborted": True, "attempts": 3, "frames": 1})

    def test_early_session_is_released_even_when_the_answer_body_hangs(self):
        r = _run_live_js("""
const localStorage = {getItem: () => null}, deleted = [];
let signal;
fetch = async (url, opts) => {
  if (opts.method === "DELETE") { deleted.push(url); return {}; }
  signal = opts.signal;
  return {status:201, headers:{get:()=>"/cam/whep/early"}, text:()=>new Promise(()=>{})};
};
""" + ACTIVE + """
await startLive(); await flush();
privacyBlocksLive = true; pauseLive(); await flush();
console.log(JSON.stringify([!!signal?.aborted, deleted, peers.length]));
""")
        self.assertEqual(r, [True, ["https://camera.invalid/cam/whep/early"], 1])

    def test_preview_fetch_overlaps_page_load_and_is_reused_only_when_active(self):
        setup = """
const localStorage = {getItem: () => null}, urls = [];
class Image extends El {
  set src(url) { urls.push(url); super.src = url; }
  get src() { return super.src; }
  get complete() { return true; }
  get naturalWidth() { return 640; }
}
$("live-poster").replaceWith = img => { els["live-poster"] = img; };
"""
        r = _run_live_js(setup + ACTIVE + """
const first = urls[0];
now += 800; await startLive(); await flush();
const img = $("live-poster");
const visible = !img.classes.has("hidden");
const reused = img.src === first;
pauseLive();
console.log(JSON.stringify([urls.length, reused, visible, img.src]));
""")
        self.assertEqual(r, [1, True, True, ""])
        paused = HEAD.replace("{{INITIAL_PRIVACY_JS}}", '{"requested":true,"confirmed":true}')
        r = _run_live_js(setup + paused + "console.log(JSON.stringify([urls.length, peers.length]));")
        self.assertEqual(r, [0, 0])

    def test_network_return_replaces_a_hung_offer_but_not_a_playing_peer(self):
        r = _run_live_js("""
const good = fetch;
fetch = () => new Promise(() => {});
startLive(); await flush(); tick(3000);
fetch = good;
listeners.online?.(); listeners.online?.(); await flush();
if (pc.connectionState === "connected") $("live").onplaying();
tick(3000); listeners.online?.(); await flush();
console.log(JSON.stringify([peers.length, liveFirst]));
""")
        self.assertEqual(r, [2, True])

    def test_network_return_retries_once_and_never_breaks_privacy(self):
        r = _run_live_js(THREE + """
RTCPeerConnection.prototype.setRemoteDescription = connect;
listeners.online?.(); listeners.online?.(); await flush();
const recovered = pc?.connectionState;
listeners.online?.(); await flush();
privacyBlocksLive = true; pauseLive(); listeners.online?.(); await flush();
console.log(JSON.stringify([recovered, peers.length, pending().length]));
""")
        self.assertEqual(r, ["connected", 4, 0])

    def test_slow_server_answer_leaves_time_for_media_and_first_picture(self):
        r = _run_live_js("""
const fast = fetch;
fetch = (...args) => { now += 7900; return fast(...args); };
""" + BLOCKED + """
tick(100); await flush();
now += 1000; state(pc, "connected"); tick(7000); await flush();
$("live").onplaying?.();
console.log(JSON.stringify([peers.length, liveFirst]));
""")
        self.assertEqual(r, [1, True])

    def test_a_slow_server_still_has_a_chance_after_one_short_timeout(self):
        r = _run_live_js("""
const good = fetch;
let release;
fetch = (...args) => new Promise(resolve => { release = () => resolve(good(...args)); });
startLive(); await flush(); tick(8000); await flush();
tick(10000); await flush();
release(); await flush();
console.log(JSON.stringify([peers.length, pc.connectionState]));
""")
        self.assertEqual(r, [2, "connected"])

    def test_queued_playing_after_track_does_not_bypass_the_watchdog(self):
        r = _run_live_js(BLOCKED + """
const v = $("live");
pc.ontrack({streams:[{}]}); v.onplaying(); tick(8000); await flush();
console.log(JSON.stringify([peers.length, liveFirst]));
""")
        self.assertEqual(r, [2, False])

    def test_playing_before_connected_is_counted_when_picture_is_ready(self):
        r = _run_live_js(BLOCKED + """
const v = $("live");
pc.ontrack({streams:[{}]}); v.readyState = 4; v.onplaying();
const before = liveFirst;
state(pc, "connected"); tick(16000);
console.log(JSON.stringify([before, peers.length, liveFirst]));
""")
        self.assertEqual(r, [False, 1, True])

    def test_start_button_plays_the_waiting_stream_even_before_ready(self):
        r = _run_live_js("""
const v = $("live"), btn = $("conn");
let plays = 0;
v.paused = true;
v.play = () => ++plays === 1 ? Promise.reject({name:"NotAllowedError"}) : Promise.resolve();
await startLive(); pc.ontrack({streams:[{}]}); await flush();
const enabled = !btn.disabled;
btn.onclick(); await flush(); v.onplaying();
privacyBlocksLive = true; pauseLive(); btn.onclick();
console.log(JSON.stringify([enabled, plays, peers.length]));
""")
        self.assertEqual(r, [True, 2, 1])

    def test_stuck_preview_refreshes_during_blocked_video(self):
        r = _run_live_js(BLOCKED + """
const img = $("live-poster"), first = img.src;
fail(); tick(2000);
const second = img.src; img.onload(); tick(2000);
console.log(JSON.stringify([first !== second, img.src !== second]));
""")
        self.assertEqual(r, [True, True])

    def test_preview_keeps_up_when_a_browser_tick_is_a_few_ms_early(self):
        r = _run_live_js(THREE + """
const img = $("live-poster");
img.onload(); tick(2000);
const previous = img.src;
img.onload(); tick(1999);
console.log(JSON.stringify(img.src !== previous));
""")
        self.assertTrue(r, "an early watchdog tick doubled the snapshot interval")

    def test_repeated_connection_failures_reduce_server_sessions(self):
        r = _run_live_js(BLOCKED + """
while (now + 5000 < 280000) {
  fail();
  if (now + pending()[0].ms >= 280000) break;
  await retry();
}
console.log(JSON.stringify({ peers: peers.length, detail: events.filter(e => e.name === "live_reconnect")[2].detail }));
""")
        self.assertLessEqual(r["peers"], 8, "the browser kept opening sessions for three minutes")
        self.assertEqual(r["detail"]["st"], "ans")
        self.assertEqual(r["detail"]["why"], "fail")

    def test_backoff_preserves_preview_and_manual_retry(self):
        r = _run_live_js(THREE + """
const img = $("live-poster"), button = $("conn");
const before = { delay: pending()[0].ms, state: peers[2].connectionState, text: button.textContent, src: img.src };
img.onload(); tick(16000); await flush();
const during = { peers: peers.length, src: img.src };
RTCPeerConnection.prototype.setRemoteDescription = connect;
button.onclick?.(); await flush();
const after = { peers: peers.length, pending: pending().length };
if (pc) state(pc, "failed");
console.log(JSON.stringify({ before, during, after, next: pending()[0]?.ms }));
""")
        self.assertEqual(r["before"]["delay"], 30000)
        self.assertEqual(r["before"]["state"], "closed")
        self.assertIn("retry", r["before"]["text"].lower())
        self.assertEqual(r["during"]["peers"], 3, "watchdog bypassed backoff")
        self.assertNotEqual(r["before"]["src"], r["during"]["src"])
        self.assertEqual(r["after"], {"peers": 4, "pending": 0})
        self.assertLessEqual(r["next"], 2500, "a successful connection must reset the delay")

    def test_backoff_stops_under_privacy_and_while_hidden(self):
        for action in ("privacyBlocksLive = true; pauseLive();", "document.hidden = true; liveHidden();"):
            with self.subTest(action=action):
                r = _run_live_js(THREE + action + """
$("conn").onclick?.(); tick(35000); await flush();
console.log(JSON.stringify([peers.length, pending().length, $("live-poster").src]));
""")
                self.assertEqual(r, [3, 0, ""])

    def test_transient_disconnect_can_recover_on_the_same_peer(self):
        r = _run_live_js("""
await startLive(); $("live").onplaying();
for (const s of ["disconnected", "connected"]) { pc.connectionState = s; pc.onconnectionstatechange(); }
console.log(JSON.stringify(timers.filter(t => t.live).length));
""")
        self.assertEqual(r, 0, "a recovered stream must not be replaced")

    def test_duplicate_state_changes_count_once_per_attempt(self):
        r = _run_live_js(BLOCKED + """
state(pc, "disconnected"); state(pc, "failed");
console.log(JSON.stringify(events.filter(e => e.name === "live_reconnect").length));
""")
        self.assertEqual(r, 1)

    def test_stuck_connecting_backs_off_after_three_watchdog_timeouts(self):
        r = _run_live_js(BLOCKED + """
const counts = [];
for (let i = 0; i < 4; i++) { tick(16000); await flush(); counts.push(peers.length); }
console.log(JSON.stringify({ counts, delay: pending()[0]?.ms, timeouts: liveStart.to }));
""")
        self.assertEqual(r["counts"], [2, 3, 3, 3])
        self.assertEqual(r["delay"], 30000)
        self.assertEqual(r["timeouts"], 3)


if __name__ == "__main__":
    unittest.main()
