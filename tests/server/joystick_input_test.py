"""Run the phone's joystick handlers against a fake clock and deferred network replies."""
from pathlib import Path
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[2] / "server/index.html").read_text()
JOYSTICK = HTML[HTML.index("const stick ="):HTML.index("// ======================= push-to-talk")]
API = HTML[HTML.index("async function api("):HTML.index("const fmtTime =")]
MOVE = HTML[HTML.index("let framePos ="):HTML.index("function videoRect(")]
PAUSE = HTML[HTML.index("function pauseLive("):HTML.index("// A connected stream")]

HARNESS = r"""
const assert = require("node:assert/strict");
const els = {}, calls = [], timeouts = new Map(), intervals = new Map();
let privacyBlocksLive = false, curTab = "live", liveWanted = true, failedStarts = 0, seq = 0;
let live = {status: "ok"};
const renderLive = l => { live = l; };
const track = () => {}, stopLive = () => {}, hidePreview = () => {}, renderLiveBox = () => {};
function $(name) {
  const handlers = {}, classes = new Set();
  return els[name] ||= {
    classList: { add: k => classes.add(k), remove: k => classes.delete(k), contains: k => classes.has(k), toggle() {} },
    style: {}, textContent: "", activeElement: {tagName: "BODY"}, setPointerCapture() {},
    querySelector: sel => sel.startsWith(".sheet") ? null : $(sel),
    getBoundingClientRect: () => ({left: 0, top: 0, width: 176, height: 176}),
    addEventListener: (type, fn) => { handlers[type] = fn; },
    emit: (type, pointerId = 1, clientX = 160) => handlers[type]?.({
      type, pointerId, clientX, clientY: 88, key: "ArrowLeft", preventDefault() {}
    })
  };
}
const document = $("document"), window = $("window");
const setInterval = fn => { intervals.set(++seq, fn); return seq; };
const clearInterval = id => intervals.delete(id);
const setTimeout = (fn, ms) => { timeouts.set(++seq, {fn, ms}); return seq; };
const clearTimeout = id => timeouts.delete(id);
const step = () => { for (const fn of intervals.values()) fn(); };
const expire = () => { for (const [id, t] of timeouts) if (t.ms <= 3000) { timeouts.delete(id); t.fn(); } };
const fetch = (path, opts) => new Promise(resolve => {
  assert.equal(path, "/api/nudge");
  calls.push({ ...JSON.parse(opts.body), signal: opts.signal,
    reply: body => resolve({ok: true, status: 200, json: async () => body}) });
});
const flush = () => new Promise(setImmediate);
"""


class JoystickInput(unittest.TestCase):
    def run_js(self, scenario):
        code = HARNESS + API + MOVE + PAUSE + "\n" + JOYSTICK + "\n(async () => {\n" + scenario + "\n})();"
        result = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stalled_nudge_unlocks_for_current_direction_only_while_held(self):
        self.run_js("""
stick.emit("pointerdown"); step();
assert.equal(calls.length, 1, "only one nudge may be in flight");
stick.emit("pointermove", 1, 10);
expire(); await flush(); step();
assert.equal(calls.length, 2, "a stalled response blocked the held joystick");
assert.ok(calls[0].signal.aborted && calls[1].vx < 0);
document.emit("keydown"); assert.equal(calls.length, 2, "keyboard must not overlap a hold");
calls[0].reply({limit: "right"}); await flush(); step();
assert.equal(calls.length, 2, "retired reply unlocked the next request");
assert.doesNotMatch($("move-note").textContent, /limit/i);
stick.emit("pointerup"); expire(); await flush(); step();
assert.equal(calls.length, 2, "release must not retry a timed-out move");
stick.emit("pointerdown");
assert.equal(calls.length, 3);
""")

    def test_only_original_finger_controls_the_gesture(self):
        self.run_js("""
stick.emit("pointerdown"); calls[0].reply({}); await flush();
stick.emit("pointerdown", 2, 0); stick.emit("pointermove", 2, 0); stick.emit("pointerup", 2);
step();
assert.ok(calls.length === 2 && calls[1].vx > 0, "other finger replaced or ended a hold");
stick.emit("pointerup");
assert.equal(intervals.size, 0);
""")

    def test_cancel_or_pause_does_not_resume_old_motion(self):
        self.run_js("""
for (const event of ["pointercancel", "lostpointercapture", "blur", "pagehide", "hidden", "privacy", "tab"]) {
  const n = calls.length + 1;
  stick.emit("pointerdown");
  assert.equal(calls.length, n, "previous gesture blocked the next one");
  if (event === "blur" || event === "pagehide") window.emit(event);
  else if (event === "hidden") { document.hidden = true; pauseLive(); }
  else if (event === "privacy") { privacyBlocksLive = true; pauseLive(); stick.emit("pointerdown"); }
  else if (event === "tab") { curTab = "today"; pauseLive(); }
  else stick.emit(event);
  assert.ok(calls.at(-1).signal.aborted, event + " did not cancel a pending command");
  document.hidden = privacyBlocksLive = false; curTab = "live";
  calls.at(-1).reply({}); await flush(); step();
  assert.equal(calls.length, n, event + " left a movement active");
  assert.equal(intervals.size, 0);
}
""")

    def test_directional_limit_and_next_unrestricted_tick(self):
        self.run_js("""
stick.emit("pointerdown"); stick.emit("pointerup");
calls[0].reply({limit: "right"}); await flush();
assert.match($("move-note").textContent, /reports its right limit/i);
assert.doesNotMatch($("move-note").textContent, /obstruction/i);
document.emit("keydown"); calls[1].reply({ok: true}); await flush();
assert.equal($("move-note").textContent, "");
assert.equal(timeouts.size, 0);
""")

    def test_limits_expire_and_yield_to_newer_feedback(self):
        self.run_js("""
for (const action of ["expire", "pause", "newNote"]) {
  stick.emit("pointerdown"); stick.emit("pointerup");
  calls.at(-1).reply({limit:"right"}); await flush();
  assert.match($("move-note").textContent, /limit/i);
  if (action === "newNote") $("move-note").textContent = "Search stopped.";
  if (action === "pause") pauseLive(); else expire();
  assert.equal($("move-note").textContent, action === "newNote" ? "Search stopped." : "");
}
""")

    def test_reversals_and_newest_tap_retire_old_feedback(self):
        self.run_js("""
stick.emit("pointerdown"); stick.emit("pointermove", 1, 10);
calls[0].reply({limit:"right"}); await flush();
assert.equal($("move-note").textContent, "");
step(); stick.emit("pointerup");
stick.emit("pointerdown"); stick.emit("pointerup");
assert.equal(calls.length, 3, "a stale reply swallowed a new tap");
assert.ok(calls[1].signal.aborted);
calls[1].reply({limit:"left"}); await flush();
assert.equal($("move-note").textContent, "");
$("move-note").textContent = "Search stopped.";
calls[2].reply({limit:"right"}); await flush();
assert.equal($("move-note").textContent, "Search stopped.");
""")

    def test_alignment_hold_allows_manual_steering_and_yields_to_busy(self):
        self.run_js("""
stick.emit("pointerdown");
calls[0].reply({limit:"right", pan_alignment:"mismatch"}); await flush();
assert.equal(live.pan_alignment, "mismatch");
assert.match($("move-note").textContent, /counter.*right/i);
assert.doesNotMatch($("move-note").textContent, /obstruction/i);
stick.emit("pointermove", 1, 10); step();
assert.equal($("move-note").textContent, "");
assert.ok(calls[1].vx < 0);
calls[1].reply({}); await flush(); stick.emit("pointerup");
live.pan_alignment = "verify";
await assert.rejects(moveCamera("/api/goto", {}), /paused/);
live.pan_alignment = "checking";
await assert.rejects(moveCamera("/api/aim", {}), /checking/);
stick.emit("pointerdown"); step(); document.emit("keydown");
assert.equal(calls.length, 2);
""")


if __name__ == "__main__":
    unittest.main()
