"""Exercise the gap between the first screen and the rest of the phone page."""
import re
import unittest

from morning_connection_test import HTML, _run_live_js

SOURCE = HTML.read_text()
# Execute the same inline code the browser has at the end of the stage.
BOOT = "\n".join(re.findall(r"<script>(.*?)</script>", SOURCE.split('id="privacy-note"')[0], re.S))
BOOT = BOOT.replace("{{INITIAL_PRIVACY_JS}}", '{"requested":false,"confirmed":true}')
ROOM = BOOT.replace("{{INITIAL_LIVE_JS}}", """{status:"ok",t:100,det_t:100,present:true,
    box:[.2,.2,.5,.7],privacy:{requested:false,confirmed:true}}""")
BOOT = BOOT.replace("{{INITIAL_LIVE_JS}}", "null")
SETUP = """
const urls = [], handlers = {}, label = {};
const localStorage = {getItem: () => null};
document.addEventListener = (k,fn) => handlers[k] = fn;
document.removeEventListener = k => delete handlers[k];
$("live-badge").querySelector = () => label;
$("pet-box").style = {};
$("stage").getBoundingClientRect = () => ({width:390,height:506});
$("live-poster").replaceWith = img => { els["live-poster"] = img; };
class Image extends El {
  set src(url) { urls.push(url); super.src = url; }
  get src() { return super.src; }
  get complete() { return true; }
  get naturalWidth() { return 640; }
}
now += 200;
"""


class PhoneStartTest(unittest.TestCase):
    def test_fresh_box_appears_on_early_video_only_and_clears_on_lock(self):
        result = _run_live_js(SETUP + ROOM + """
await flush();
const box=$("pet-box"), shown=()=>box.classes.has("on");
const preview=shown();
peers[0].ontrack({streams:[{}]});
now+=250; $("live").onplaying();
const playing=shown(), left=box.style.left;
document.hidden=true; handlers.visibilitychange?.();
console.log(JSON.stringify([preview,playing,left,shown()]));
""")
        self.assertEqual(result, [False, True, "78px", False])

    def test_early_play_then_lock_keeps_the_completed_load_separate_from_resume(self):
        result = _run_live_js(SETUP + ROOM + """
await flush(); peers[0].ontrack({streams:[{}]});
now+=250; $("live").onplaying(); now+=50;
document.hidden=true; handlers.visibilitychange?.(); now+=10000;
document.hidden=false; handlers.visibilitychange?.(); now+=100;
await startLive(); now+=300; $("live").onplaying();
console.log(JSON.stringify([events.filter(e=>e.name==="live_first_frame").map(e=>[e.detail.k,e.detail.start_ms]),
    events.filter(e=>e.name==="live_pet_box").map(e=>e.ms)]));
""")
        self.assertEqual(result, [[["load", 450], ["resume", 400]], [450]])

    def test_preview_before_end_of_html_then_single_request_and_single_peer(self):
        result = _run_live_js(SETUP + BOOT + """
const visible = !$("live-poster").classes.has("hidden");
const caption = label.textContent;
now += 650; await startLive(); await flush();
now += 150; $("live").onplaying();
const pic = events.filter(e => e.name === "live_first_picture");
console.log(JSON.stringify([visible, caption, urls.length, peers.length, pic.length,
    pic[0]?.ms, pic[0]?.detail.source, events.find(e => e.name === "live_first_frame")?.detail.open_ms]));
""")
        self.assertEqual(result, [True, "PREVIEW", 1, 1, 1, 200, "preview", 1000])

    def test_hidden_during_page_download_discards_the_picture_and_the_peer(self):
        result = _run_live_js(SETUP + BOOT + """
const poster = $("live-poster");
document.hidden = true;
handlers.visibilitychange?.(); await flush();
poster.onload?.();
console.log(JSON.stringify([poster.src, poster.classes.has("hidden"), peers[0].connectionState]));
""")
        self.assertEqual(result, ["", True, "closed"])

    def test_early_picture_and_hidden_time_survive_a_replacement_peer(self):
        result = _run_live_js(SETUP + BOOT + """
now += 50; document.hidden = true; handlers.visibilitychange?.();
now += 10000; document.hidden = false; handlers.visibilitychange?.();
now += 200; await startLive(); await flush();
now += 150; $("live-poster").onload(); now += 50; $("live").onplaying();
const frame = events.find(e => e.name === "live_first_frame").detail;
console.log(JSON.stringify([events.filter(e => e.name === "live_first_picture").map(e=>e.ms),
    frame.open_ms, frame.hid, peers.length]));
""")
        self.assertEqual(result, [[200], 650, 10000, 2])

    def test_pause_during_download_stops_the_picture_and_sends_one_request(self):
        result = _run_live_js(SETUP + """
const baseFetch=fetch, calls=[];
fetch=async (url, opts) => {
  if (url!=="/api/privacy") return baseFetch(url, opts);
  calls.push([opts.method, JSON.parse(opts.body).on]);
  return {ok:true,json:async()=>({privacy_status:{requested:true,confirmed:true}})};
};
""" + BOOT + """
await flush(); $("privacy-btn").onclick?.(); await flush();
const early=[$("live-poster").src, peers[0].connectionState, calls.length];
let privacyBusy=false, privacyPending=0, privacyUncertain=false, privacyIntentFloor=null, privacyView=null;
const api=()=>{throw Error("duplicate request")}, live=null, pollLive=async()=>{};
const renderPrivacy=()=>{privacyBlocksLive=!!privacyView?.requested; if(privacyBlocksLive)pauseLive();};
""" + SOURCE[SOURCE.index('$("privacy-btn").onclick = async'):SOURCE.index("// Where the 16:9 picture")] + """
privacyBlocksLive=true;
if(window.__earlyPause) await $("privacy-btn").onclick();
console.log(JSON.stringify([early, calls, privacyView?.confirmed, privacyBlocksLive, peers.length]));
""")
        self.assertEqual(result, [["", "closed", 1], [["POST", True]], True, True, 1])

    def test_playback_can_begin_before_the_end_of_html_without_restarting_the_track(self):
        result = _run_live_js(SETUP + BOOT + """
await flush();
const v = $("live"), stream = {};
peers[0].ontrack({streams:[stream]});
const attached = v.srcObject === stream;
v.readyState = 4; now += 250; v.onplaying?.();
const visible = $("live-poster").classes.has("hidden");
now += 400; await startLive(); await flush();
const frames = events.filter(e => e.name === "live_first_frame");
console.log(JSON.stringify([attached, visible, peers.length, v.srcObject === stream, frames.length,
    frames[0]?.detail.open_ms, urls.length]));
""")
        self.assertEqual(result, [True, True, 1, True, 1, 450, 1])

    def test_video_first_or_resume_with_a_retry_gets_one_picture_time_each(self):
        result = _run_live_js("""
await startLive(); now += 300; $("live").onplaying();
document.hidden = true; liveHidden(); now += 7000; document.hidden = false; liveShown(); await flush();
now += 150; $("live-poster").onload();
now += 100; await startLive(); await flush();
now += 800; $("live").onplaying();
console.log(JSON.stringify(events.filter(e => e.name === "live_first_picture")
    .map(e => [e.detail.k,e.detail.source,e.ms])));
""")
        self.assertEqual(result, [["load", "video", 300], ["resume", "preview", 150]])

    def test_audio_alone_does_not_hide_a_picture_or_end_the_start_timer(self):
        for early in (False, True):
            with self.subTest(early=early):
                result = _run_live_js(SETUP + (BOOT if early else "await startLive();") + """
await flush();
const v = $("live"), img = $("live-poster");
img.onload?.();
peers[0].ontrack({streams:[{}]});
v.readyState = 4; v.videoWidth = v.videoHeight = 0;
now += 100; v.onplaying();
const pending = !img.classes.has("hidden");
if (!liveWanted) await startLive();
const began = liveFirst;
now += 250; v.videoWidth = 640; v.videoHeight = 360; v.onresize?.();
console.log(JSON.stringify([pending, began, liveFirst, img.classes.has("hidden"),
    events.filter(e => e.name === "live_first_frame").map(e=>e.detail.open_ms)]));
""")
                self.assertEqual(result, [True, False, True, True, [550]])


if __name__ == "__main__":
    unittest.main()
