"""Phone framing, player freshness and asynchronous status races, without a camera."""
from pathlib import Path
import re
import subprocess
import unittest

from morning_connection_test import _run_live_js

HTML = (Path(__file__).resolve().parents[2] / "server/index.html").read_text()


def function(name):
    return re.search(r"^function " + name + r"\(.*?^}\n", HTML, re.M | re.S).group()


def run_js(script):
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise AssertionError(result.stderr)


class LiveFraming(unittest.TestCase):
    def frame(self, scenario):
        js = r"""
const assert = require("node:assert/strict");
const curTab = "live", PET = {name:"Pet"}, els = {}, pc = {connectionState:"connected"};
const api = () => {}, store = () => {}, track = () => {}, matchMedia = () => ({matches:false});
let now = 1000000, liveFirst = true, privacyBlocksLive = false;
Date.now = () => now;
function $(id) {
  const cls = new Set();
  return els[id] ||= {style:{setProperty(){}}, addEventListener(){}, setAttribute(){},querySelector:()=>({}),
    classList:{contains:k=>cls.has(k),add:k=>cls.add(k),remove:k=>cls.delete(k),toggle:(k,on)=>on?cls.add(k):cls.delete(k)},
    getBoundingClientRect:()=>({left:0,top:0,width:390,height:506})};
}
const box = [.04,.3,.16,.6];
let live = {status:"ok", t:1000, det_t:1000, box, present:true};
"""
        js += "".join(function(name) for name in ("badgeState", "visibleBox", "pictureRect", "positionBox", "renderLiveBox"))
        js += HTML[HTML.index("let framePos ="):HTML.index("// ======================= mark the pet")]
        run_js(js + scenario)

    def test_transient_miss_holds_crop_but_loss_and_search_show_the_whole_room(self):
        self.frame("""
renderLiveBox(); assert.ok(videoRect().w > 800);
live.box = null; now += 350; renderLiveBox(); assert.ok(videoRect().w > 800);
now += 5000; renderLiveBox(); assert.equal(videoRect().w, 390, "stuck on the left side of an empty room");
live.box = box; renderLiveBox(); assert.ok(videoRect().w > 800);
live.searching = true; renderLiveBox(); assert.equal(videoRect().w, 390);
live.searching = false; setFrame(true); renderLiveBox(); assert.equal(videoRect().w,390);
setFrame(false); assert.ok(videoRect().w > 800);
""")

    def test_preview_taps_match_visible_pixels_and_resume_restores_the_box(self):
        self.frame("""
renderLiveBox(); liveFirst = false; renderLiveBox();
const v = videoRect();
assert.ok(Math.abs((351 - v.x) / v.w - .9) < .001, "tap on the right aimed left during preview");
assert.ok(v.y > 140);
$("pet-box").style.display = "none"; liveFirst = true; renderLiveBox();
assert.notEqual($("pet-box").style.display,"none", "a privacy pause hid the box for the rest of the session");
""")

    def test_manual_movement_and_oversize_pet_use_the_whole_picture(self):
        self.frame("""
renderLiveBox(); moveCamera("/api/nudge", {vx:1,vy:0});
assert.equal(videoRect().w, 390);
assert.ok(!$("pet-box").classList.contains("on"));
now += 3200; renderLiveBox(); assert.ok(videoRect().w > 800);
live.box = [.1,.2,.8,.8]; renderLiveBox(); assert.equal(videoRect().w,390);
live.box = [.1,.2,.52,.8]; renderLiveBox(); assert.equal(videoRect().w,390);
live.box = box; renderLiveBox(); assert.ok(videoRect().w > 800);
""")

    def test_do_not_paint_new_detections_over_a_paused_or_stalled_picture(self):
        self.frame("""
let stallSince = 0;
renderLiveBox(); assert.ok($("pet-box").classList.contains("on"));
$("live").paused = true; renderLiveBox();
assert.ok(!$("pet-box").classList.contains("on"));
assert.equal(videoRect().w,390);
$("live").paused = false; stallSince = now - 3000; renderLiveBox();
assert.ok(!$("pet-box").classList.contains("on"));
stallSince = 0; renderLiveBox(); assert.ok($("pet-box").classList.contains("on"));
""")

    def test_stalled_picture_is_not_masked_by_advancing_audio_time(self):
        result = _run_live_js("""
const v=$("live"); let onFrame;
v.requestVideoFrameCallback = fn => { onFrame = fn; return 1; };
await startLive(); v.readyState=4; v.onplaying();
for (let i=0;i<7;i++) { if (onFrame) onFrame(); v.currentTime += 2; tick(2000); }
const before=peers.length;
for (let i=0;i<6;i++) { v.currentTime += 2; tick(2000); await flush(); }
console.log(JSON.stringify([before,peers.length,events.filter(e=>e.name==="live_stall").length]));
""")
        self.assertEqual(result, [1, 2, 1])

    def test_disconnected_or_paused_picture_cannot_be_live(self):
        result = _run_live_js(function("badgeState") + """
await startLive(); const v=$("live"); v.readyState=4; v.onplaying();
const badge=()=>badgeState({status:"ok"},v)[0];
const normal=badge(); pc.connectionState="failed"; pc.onconnectionstatechange();
const failed=badge(); await startLive(); const pending=badge();
v.paused=true; v.onplaying();
console.log(JSON.stringify([normal,failed,pending,badge()]));
""")
        self.assertEqual(result[0], "LIVE")
        self.assertNotIn("LIVE", result[1:])

    def test_old_polls_and_retired_event_sources_do_not_replace_newer_status(self):
        run_js(r"""
const assert = require("node:assert/strict");
let paints=[], reply, fail, paused=false;
const renderLive = l => paints.push(l?.t || null);
const renderPrivacy = l => {if(l?.privacy?.requested) paused=true;};
const api = () => new Promise((ok,err) => { reply=ok;fail=err; });
class EventSource {close(){}}
const window={EventSource};
""" + HTML[HTML.index("let liveES ="):HTML.index("function renderLive(l)")] + """
(async()=>{
const pending=pollLive();
startLiveStream();
liveES.onmessage({data:'{"t":200}'});
reply({t:100,privacy:{requested:true}});await pending;
const next=pollLive();
liveES.onmessage({data:'{"t":300}'});
fail(Error("timeout"));await next;
const retired=liveES;stopLiveStream();startLiveStream();
liveES.onmessage({data:'{"t":340}'});
retired.onmessage({data:'{"t":270}'});
assert.deepEqual(paints,[200,300,340]);
assert.ok(paused, "never discard a privacy request");
})();
""")


if __name__ == "__main__":
    unittest.main()
