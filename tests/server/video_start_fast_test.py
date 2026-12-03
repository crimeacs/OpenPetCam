"""Verify video_start optimizations preserve fail-closed privacy and speed up startup."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
import app  # noqa: E402

HTML = ROOT / "server/index.html"


def _run_boot_scenario(initial_privacy_js, hidden=False):
    src = HTML.read_text()
    priv_fns = []
    for name in ("showPrivacy", "privacyHeadline", "privacyNotice", "renderPrivacy"):
        start = src.index(f"function {name}(")
        end = src.index("\nfunction ", start + 1) if name != "renderPrivacy" else src.index('$("privacy-btn").onclick', start)
        priv_fns.append(src[start:end])
    start_section = src[src.index("// ======================= start ======================="):src.index("setInterval(() => { if (!document.hidden && curTab === \"live\")")]
    start_section = start_section.replace("{{INITIAL_PRIVACY_JS}}", initial_privacy_js).replace("{{INITIAL_LIVE_JS}}", "null")
    live_section = src[src.index("let pc = null"):src.index("function showSound(")]
    code = r'''
let now = 100000, peers = [], intervals = [], timers = [], events = [];
Date.now = () => now;
const performance = { now: () => now - 100000 };
const els = {};
class El {
  constructor() { this.textContent = ""; this.disabled = false; this.attrs = {}; this.style = {}; this.classes = new Set();
    this.classList = { toggle: (k, on) => on ? this.classes.add(k) : this.classes.delete(k), add: k => this.classes.add(k), remove: k => this.classes.delete(k) }; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] || null; }
  removeAttribute(k) { delete this.attrs[k]; }
  pause() {} load() {}
}
const $ = id => els[id] || (els[id] = new El());
const document = { hidden: ''' + ("true" if hidden else "false") + r''' };
const location = { href: "https://camera.invalid/" };
const track = (name, detail, ms) => events.push({ name, detail: detail || {}, ms });
const setInterval = (fn) => { intervals.push(fn); return intervals.length; };
const setTimeout = (fn, ms) => { timers.push({ fn, ms, live: true }); return timers.length; };
const clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].live = false; };
const fetch = async () => ({ status: 201, headers: { get: () => "/cam/whep/1" }, text: async () => "answer" });
class RTCPeerConnection {
  constructor() { this.connectionState = "new"; this.iceGatheringState = "complete"; peers.push(this); }
  addTransceiver() {}
  async createOffer() { return { sdp: "offer" }; }
  async setLocalDescription(d) { this.localDescription = d; }
  async setRemoteDescription() { this.connectionState = "connected"; this.onconnectionstatechange(); }
  close() { this.connectionState = "closed"; }
}
let privacyBusy = false, privacyView = null, privacyPending = 0, privacyIntentFloor = null, privacyUncertain = false;
let curTab = "live", live = null;
const cancelTalkForPrivacy = () => {}, pollLive = async () => {}, renderLive = () => {}, showTab = () => {}, setFrame = () => {}, recall = () => null;
''' + live_section + "\n" + "".join(priv_fns) + "\n" + start_section + r'''
(async () => {
  for (let i = 0; i < 8; i++) await Promise.resolve();
  console.log(JSON.stringify({ blocked: privacyBlocksLive, peers: peers.length, liveStart }));
})();
'''
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


class VideoStartFastTest(unittest.TestCase):
    def test_page_injects_initial_privacy_and_defaults_to_null(self):
        default_html = app.page("index.html").decode()
        self.assertIn("const INITIAL_PRIVACY = null;", default_html)
        custom = app.page("index.html", INITIAL_PRIVACY_JS='{"requested":false,"confirmed":true}').decode()
        self.assertIn('const INITIAL_PRIVACY = {"requested":false,"confirmed":true};', custom)

    def test_fail_closed_when_initial_privacy_is_missing_paused_or_unconfirmed(self):
        for payload in ("null", '{"requested":true,"confirmed":true}', '{"requested":false,"confirmed":false}'):
            with self.subTest(payload=payload):
                res = _run_boot_scenario(payload)
                self.assertTrue(res["blocked"])
                self.assertEqual(res["peers"], 0)

    def test_confirmed_unpaused_initial_privacy_starts_live_once_immediately(self):
        res = _run_boot_scenario('{"requested":false,"confirmed":true}')
        self.assertFalse(res["blocked"])
        self.assertEqual(res["peers"], 1)

    def test_hidden_start_with_unlocked_privacy_preserves_load_kind_without_opening_webrtc(self):
        res = _run_boot_scenario('{"requested":false,"confirmed":true}', hidden=True)
        self.assertFalse(res["blocked"])
        self.assertEqual(res["peers"], 0)
        self.assertEqual(res["liveStart"]["k"], "load")
        self.assertEqual(res["liveStart"]["why"], "hidden")

    def test_wait_ice_resolves_on_first_candidate_before_timeout(self):
        src = HTML.read_text()
        fn = src[src.index("function waitIce("):src.index("function stopLive(")]
        code = fn + r'''
const listeners = {};
const conn = {
  iceGatheringState: "gathering",
  addEventListener(type, h) { (listeners[type] ||= []).push(h); }
};
const t0 = Date.now();
waitIce(conn, 2000).then(() => {
  console.log(JSON.stringify({ elapsed: Date.now() - t0 }));
});
setTimeout(() => {
  for (const h of (listeners.icecandidate || [])) h({ candidate: { candidate: "candidate:1" } });
}, 10);
'''
        r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(json.loads(r.stdout)["elapsed"], 500)

    def test_deferred_requests_board_proxy_waits_for_script_load(self):
        src = HTML.read_text()
        block = src[src.index("let _reqBoard = null"):src.index('$("report-open").onclick')]
        code = r'''
const handlers = {}, opened = [];
const api = () => {}, clientState = () => ({}), track = () => {};
const el = { addEventListener(ev, fn) { (handlers[ev] ||= []).push(fn); } };
const document = { querySelector: () => el };
const window = {};
''' + block + r'''
const p = requestBoard.open({ lane: "monitoring", goal: "video_start" });
window.OpenPetRequests = { mount: () => ({ open: (opts) => { opened.push(opts); return "ok"; } }) };
for (const fn of (handlers.load || [])) fn();
p.then(v => console.log(JSON.stringify({ v, opened })));
'''
        r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out, {"v": "ok", "opened": [{"lane": "monitoring", "goal": "video_start"}]})

        # Also works during document.readyState === "loading" before the defer script tag is parsed.
        code_loading = r'''
const docHandlers = {}, opened = [];
const api = () => {}, clientState = () => ({}), track = () => {};
const document = {
  readyState: "loading",
  addEventListener(ev, fn) { (docHandlers[ev] ||= []).push(fn); },
  querySelector: () => null,
};
const window = {};
''' + block + r'''
const p = requestBoard.open({ lane: "monitoring", goal: "cpu" });
document.readyState = "interactive";
window.OpenPetRequests = { mount: () => ({ open: (opts) => { opened.push(opts); return "ok2"; } }) };
for (const fn of (docHandlers.DOMContentLoaded || [])) fn();
p.then(v => console.log(JSON.stringify({ v, opened })));
'''
        r2 = subprocess.run(["node", "-e", code_loading], capture_output=True, text=True, timeout=10)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout), {"v": "ok2", "opened": [{"lane": "monitoring", "goal": "cpu"}]})

    def test_versioned_static_assets_are_immutable_and_root_includes_initial_privacy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(app, "STATE_DIR", tmp.name), \
             patch.object(app.Handler, "authed", return_value=True), \
             patch.object(app.Handler, "device", return_value={"id": "d1"}), \
             patch.object(app.Handler, "session_headers", return_value={}):
            srv = app.AppServer(("127.0.0.1", 0), app.Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(srv.shutdown)
            self.addCleanup(srv.server_close)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            with urllib.request.urlopen(base + "/requests.js?v=abc123") as r:
                self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            with urllib.request.urlopen(base + "/requests.css?v=abc123") as r:
                self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            with urllib.request.urlopen(base + "/requests.js") as r:
                self.assertNotIn("immutable", r.headers.get("Cache-Control", ""))
            with urllib.request.urlopen(base + "/themes.css?v=abc123") as r:
                self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            with urllib.request.urlopen(base + "/theme-app.js?v=abc123") as r:
                self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            with urllib.request.urlopen(base + "/") as r:
                body = r.read().decode()
                self.assertIn('const INITIAL_PRIVACY = {"requested":false', body)
                self.assertIn('const INITIAL_LIVE = ', body)

    def test_head_early_webrtc_fail_closed_and_adopted_once(self):
        src = HTML.read_text()
        head_start = src.index('<meta name="theme-color"')
        head_end = src.index('<link rel="stylesheet" href="/themes.css')
        head_snippet = src[head_start:head_end].split("<script>", 1)[1].rsplit("</script>", 1)[0]
        priv_fns = []
        for name in ("showPrivacy", "privacyHeadline", "privacyNotice", "renderPrivacy"):
            start = src.index(f"function {name}(")
            end = src.index("\nfunction ", start + 1) if name != "renderPrivacy" else src.index('$("privacy-btn").onclick', start)
            priv_fns.append(src[start:end])
        live_section = src[src.index("let pc = null"):src.index("function showSound(")]
        start_section = src[src.index("// ======================= start ======================="):src.index("setInterval(() => { if (!document.hidden && curTab === \"live\")")]

        def run_head(priv_js, hidden=False):
            code = r'''
let now = 100000, peers = [], intervals = [], timers = [], events = [];
Date.now = () => now;
const performance = { now: () => now - 100000 };
const window = {};
const els = {};
class El {
  constructor() { this.textContent = ""; this.disabled = false; this.attrs = {}; this.style = {}; this.classes = new Set(["hidden"]);
    this.classList = { toggle: (k, on) => on ? this.classes.add(k) : this.classes.delete(k), add: k => this.classes.add(k), remove: k => this.classes.delete(k) }; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] || null; }
  removeAttribute(k) { delete this.attrs[k]; }
  set src(v) { this.attrs.src = v; }
  get src() { return this.attrs.src || ""; }
  pause() {} load() {}
}
const $ = id => els[id] || (els[id] = new El());
const document = { hidden: ''' + ("true" if hidden else "false") + r''', getElementById: id => $(id) };
const location = { href: "https://camera.invalid/" };
const localStorage = { getItem: () => null };
const track = (name, detail, ms) => events.push({ name, detail: detail || {}, ms });
const setInterval = (fn) => { intervals.push(fn); return intervals.length; };
const setTimeout = (fn, ms) => { timers.push({ fn, ms, live: true }); return timers.length; };
const clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].live = false; };
const fetch = async () => ({ status: 201, headers: { get: () => "/cam/whep/1" }, text: async () => "answer" });
class RTCPeerConnection {
  constructor() { this.connectionState = "new"; this.iceGatheringState = "complete"; peers.push(this); }
  addTransceiver() {}
  async createOffer() { return { sdp: "offer" }; }
  async setLocalDescription(d) { this.localDescription = d; }
  async setRemoteDescription() { this.connectionState = "connected"; this.onconnectionstatechange(); }
  close() { this.connectionState = "closed"; }
}
''' + head_snippet.replace("{{INITIAL_PRIVACY_JS}}", priv_js) + r'''
let privacyBusy = false, privacyView = null, privacyPending = 0, privacyIntentFloor = null, privacyUncertain = false;
let curTab = "live", live = null;
const cancelTalkForPrivacy = () => {}, pollLive = async () => {}, renderLive = () => {}, showTab = () => {}, setFrame = () => {}, recall = () => null;
''' + live_section + "\n" + "".join(priv_fns) + "\n" + start_section.replace("{{INITIAL_PRIVACY_JS}}", priv_js).replace("{{INITIAL_LIVE_JS}}", "null") + r'''
(async () => {
  for (let i = 0; i < 10; i++) await Promise.resolve();
  const posterSrc = $("live-poster").getAttribute("src");
  $("live").onplaying?.();
  console.log(JSON.stringify({ peers: peers.length, earlyRemaining: window.__earlyLive || null, posterSrc, posterHiddenAfterPlay: $("live-poster").classes.has("hidden"), frames: events.filter(e => e.name === "live_first_frame") }));
})();
'''
            r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

        for blocked_js in ("null", '{"requested":true,"confirmed":true}', '{"requested":false,"confirmed":false}'):
            res = run_head(blocked_js)
            self.assertEqual(res["peers"], 0)
            self.assertIsNone(res["earlyRemaining"])
            self.assertIsNone(res["posterSrc"])
        active = run_head('{"requested":false,"confirmed":true}')
        self.assertEqual(active["peers"], 1, "startLive must adopt head peer without creating a second peer")
        self.assertIsNone(active["earlyRemaining"])
        self.assertTrue((active["posterSrc"] or "").startswith("/api/preview.jpg?t="))
        self.assertTrue(active["posterHiddenAfterPlay"])
        self.assertEqual(len(active["frames"]), 1)

    def _run_adopted(self, whep_status):
        """Head script starts WebRTC, startLive() adopts it mid-signalling, then the head finishes (or fails)."""
        src = HTML.read_text()
        head_start = src.index('<meta name="theme-color"')
        head_end = src.index('<link rel="stylesheet" href="/themes.css')
        head_snippet = src[head_start:head_end].split("<script>", 1)[1].rsplit("</script>", 1)[0]
        priv_fns = []
        for name in ("showPrivacy", "privacyHeadline", "privacyNotice", "renderPrivacy"):
            start = src.index(f"function {name}(")
            end = src.index("\nfunction ", start + 1) if name != "renderPrivacy" else src.index('$("privacy-btn").onclick', start)
            priv_fns.append(src[start:end])
        live_section = src[src.index("let pc = null"):src.index("function showSound(")]
        start_section = src[src.index("// ======================= start ======================="):src.index("setInterval(() => { if (!document.hidden && curTab === \"live\")")]
        priv_js = '{"requested":false,"confirmed":true}'
        code = r'''
let now = 100000, peers = [], intervals = [], timers = [], events = [], calls = [];
Date.now = () => now;
const performance = { now: () => now - 100000 };
const window = {};
const els = {};
class El {
  constructor() { this.textContent = ""; this.disabled = false; this.attrs = {}; this.style = {}; this.classes = new Set(["hidden"]);
    this.classList = { toggle: (k, on) => on ? this.classes.add(k) : this.classes.delete(k), add: k => this.classes.add(k), remove: k => this.classes.delete(k) }; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] || null; }
  removeAttribute(k) { delete this.attrs[k]; }
  pause() {} load() {}
}
const $ = id => els[id] || (els[id] = new El());
const document = { hidden: false, getElementById: id => $(id) };
const location = { href: "https://camera.invalid/" };
const localStorage = { getItem: () => null };
const track = (name, detail, ms) => events.push({ name, detail: detail || {}, ms });
const setInterval = (fn) => { intervals.push(fn); return intervals.length; };
const setTimeout = (fn, ms) => { timers.push({ fn, ms, live: true }); return timers.length; };
const clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].live = false; };
const WHEP_STATUS = ''' + str(whep_status) + r''';
const fetch = async (url, opts) => {
  calls.push({ url: String(url), method: (opts && opts.method) || "GET" });
  if (String(url).includes("/cam/whep") && opts && opts.method === "POST") {
    now += 300;   // the WHEP answer arrives after the page script has adopted the peer
    return { status: WHEP_STATUS, headers: { get: () => "/cam/whep/1" }, text: async () => "answer" };
  }
  return { status: 200, headers: { get: () => null }, text: async () => "", json: async () => ({}) };
};
class RTCPeerConnection {
  constructor() { this.connectionState = "new"; this.iceGatheringState = "complete"; this.remote = null; peers.push(this); }
  addTransceiver() {}
  async createOffer() { return { sdp: "offer" }; }
  async setLocalDescription(d) { this.localDescription = d; }
  async setRemoteDescription(d) { this.remote = d; this.connectionState = "connected"; this.onconnectionstatechange(); }
  close() { this.connectionState = "closed"; }
}
''' + head_snippet.replace("{{INITIAL_PRIVACY_JS}}", priv_js) + r'''
const early0 = window.__earlyLive;
let privacyBusy = false, privacyView = null, privacyPending = 0, privacyIntentFloor = null, privacyUncertain = false;
let curTab = "live", live = null;
const cancelTalkForPrivacy = () => {}, pollLive = async () => {}, renderLive = () => {}, showTab = () => {}, setFrame = () => {}, recall = () => null;
''' + live_section + "\n" + "".join(priv_fns) + "\n" + start_section.replace("{{INITIAL_PRIVACY_JS}}", priv_js).replace("{{INITIAL_LIVE_JS}}", "null") + r'''
(async () => {
  const adoptedAtStart = !!(early0 && early0.adopted);
  for (let i = 0; i < 30; i++) await Promise.resolve();
  const retries = timers.filter(t => t.live && t.fn === startLive).map(t => t.ms);
  console.log(JSON.stringify({
    adoptedAtStart, peers: peers.length,
    answered: !!(peers[0] && peers[0].remote), closed: peers[0] ? peers[0].connectionState === "closed" : null,
    deletes: calls.filter(c => c.method === "DELETE").length,
    whepUrl, reconnects: events.filter(e => e.name === "live_reconnect").length, retries,
    stages: liveStart ? Object.keys(liveStart.st).sort() : null,
  }));
})();
'''
        r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_adopted_early_peer_finishes_whep_without_delete(self):
        res = self._run_adopted(201)
        self.assertTrue(res["adoptedAtStart"], "startLive must adopt the head peer before its WHEP answer")
        self.assertEqual(res["peers"], 1)
        self.assertTrue(res["answered"], "adopted head peer must apply its WHEP answer")
        self.assertFalse(res["closed"])
        self.assertEqual(res["deletes"], 0, "adopted head peer must not DELETE its own WHEP session")
        self.assertEqual(res["whepUrl"], "https://camera.invalid/cam/whep/1")
        self.assertEqual(res["reconnects"], 0)
        for stage in ("ice", "whep", "ans"):
            self.assertIn(stage, res["stages"], "head stages after adoption must be recorded on the start")

    def test_adopted_early_peer_error_retries_quickly(self):
        res = self._run_adopted(500)
        self.assertTrue(res["adoptedAtStart"])
        self.assertEqual(res["reconnects"], 1, "a head signalling failure after adoption must call retryLive")
        self.assertEqual(res["retries"], [800])

    def test_preview_endpoint_and_device_cookie_cache_invalidation(self):
        import urllib.error
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "petcam.db")
        preview_path = os.path.join(tmp.name, "preview.jpg")
        with patch.object(app, "STATE_DIR", tmp.name), patch.object(app, "DB_PATH", db_path):
            app.init_auth_db()
            tok = app.new_device("iPhone", "127.0.0.1", "iPhone")
            dev_id = tok.split(".")[0]
            cookie = f"{app.DEVICE_COOKIE}={tok}"
            self.assertEqual(app.device_from_cookie(cookie, "127.0.0.1")["id"], dev_id)
            self.assertEqual(app.device_from_cookie(cookie, "127.0.0.1")["id"], dev_id)
            app.revoke_device(dev_id)
            self.assertIsNone(app.device_from_cookie(cookie, "127.0.0.1"))

            tok2 = app.new_device("iPhone2", "127.0.0.1", "iPhone")
            auth_cookie = f"{app.DEVICE_COOKIE}={tok2}"
            srv = app.AppServer(("127.0.0.1", 0), app.Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(srv.shutdown)
            self.addCleanup(srv.server_close)
            base = f"http://127.0.0.1:{srv.server_address[1]}"

            # Unauthenticated -> 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/preview.jpg")
            self.assertEqual(ctx.exception.code, 401)

            # Missing preview -> 404
            req = urllib.request.Request(base + "/api/preview.jpg", headers={"Cookie": auth_cookie})
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req)
            self.assertEqual(ctx2.exception.code, 404)

            # Fresh preview -> 200 JPEG, no-store
            with open(preview_path, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0preview")
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), b"\xff\xd8\xff\xe0preview")
                self.assertEqual(r.headers.get("Cache-Control"), "no-store")

            # Stale preview -> 404
            old = os.stat(preview_path).st_mtime - app.PREVIEW_MAX_AGE - 10
            os.utime(preview_path, (old, old))
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                urllib.request.urlopen(req)
            self.assertEqual(ctx3.exception.code, 404)

            # Paused camera -> 409 even when fresh preview exists
            with open(preview_path, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0preview")
            with patch.object(app, "privacy_requested", return_value=True):
                with self.assertRaises(urllib.error.HTTPError) as ctx4:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx4.exception.code, 409)


if __name__ == "__main__":
    unittest.main()
