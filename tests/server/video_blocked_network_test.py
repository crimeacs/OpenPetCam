"""Drive the real player through repeated failures after the WHEP answer."""
import unittest

from morning_connection_test import _run_live_js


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


class VideoRetryTest(unittest.TestCase):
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
