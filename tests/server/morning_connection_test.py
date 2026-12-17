"""Regression tests for morning connection resilience, app memory/latency, and systemd swap protection.

Covers:
1. MediaMTX enables WebRTC TCP fallback (:8189).
2. install.sh protects mediamtx/petcam-app from swap, caps petcam-watch, deprioritizes alert, sets vm.swappiness=10.
3. app.py does not eagerly import roomapi/roomcam/numpy on module import, while /api/room* routes work lazily.
4. motor_params() returns stale cached config immediately and refreshes single-flight in a background thread.
5. day_report() avoids repeated full obs scans within 10 s while staying exact on DB writes, DB_PATH, TZ, and labels.
6. device_from_cookie() uses a 15 s TTL and avoids concurrent cold-cache SQLite last_seen write stampedes.
7. /healthz and /auth skip petconf.refresh().
8. index.html kickPlay() ignores AbortError and retired peers while keeping NotAllowedError prompt/telemetry.
9. index.html showPreview() refreshes #live-poster every >= 2.5 s while !liveFirst and recovers after onerror.
10. index.html defers refreshTrace() (/api/day) from the 400 ms boot timer until liveFirst or 2500 ms fallback.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))

HTML = ROOT / "server/index.html"
MEDIAMTX = ROOT / "server/mediamtx.yml"
INSTALL = ROOT / "server/install.sh"


def _import_app():
    import app  # noqa: E402
    return app


def _unit_block(inst_text, unit_name):
    m = re.search(
        r"cat > /etc/systemd/system/" + re.escape(unit_name) + r" <<['\"]?UNIT['\"]?\n(.*?)\nUNIT\n",
        inst_text,
        re.S,
    )
    assert m, f"{unit_name} block not found in install.sh"
    return m.group(1)


class ConfigAndSystemdTests(unittest.TestCase):
    def test_mediamtx_enables_webrtc_tcp_fallback(self):
        mtx = MEDIAMTX.read_text()
        self.assertRegex(mtx, r"(?m)^webrtcLocalUDPAddress:\s*:8189\b")
        self.assertRegex(mtx, r"(?m)^webrtcLocalTCPAddress:\s*'?(:8189)'?(?:\s|$|#)")

    def test_install_sh_protects_services_from_swap_and_sets_swappiness(self):
        inst = INSTALL.read_text()
        app_unit = _unit_block(inst, "petcam-app.service")
        mtx_unit = _unit_block(inst, "mediamtx.service")
        watch_unit = _unit_block(inst, "petcam-watch.service")
        alert_unit = _unit_block(inst, "petcam-alert.service")

        self.assertRegex(app_unit, r"(?m)^MemoryLow=48M$")
        self.assertRegex(mtx_unit, r"(?m)^MemoryLow=32M$")
        self.assertRegex(watch_unit, r"(?m)^MemoryHigh=180M$")
        self.assertRegex(watch_unit, r"(?m)^MemoryMax=260M$")
        self.assertRegex(alert_unit, r"(?m)^Nice=10$")
        self.assertIn("vm.swappiness=10", inst)
        self.assertIn("sysctl", inst)


class AppImportAndRoutesTests(unittest.TestCase):
    def test_app_does_not_eagerly_import_roomapi_or_numpy(self):
        env = dict(os.environ, PETCAM_SITE_ENV=str(ROOT / "config/site.env.example"))
        code = (
            "import json, sys; "
            f"sys.path.insert(0, {str(ROOT / 'server')!r}); "
            "import app; "
            "print(json.dumps({m: (m in sys.modules) for m in ('roomapi', 'roomcam', 'numpy')}))"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(r.returncode, 0, f"importing app failed: {r.stderr}")
        loaded = json.loads(r.stdout)
        self.assertEqual(loaded, {"roomapi": False, "roomcam": False, "numpy": False})

    def test_room_api_routes_work_with_lazy_roomapi(self):
        app = _import_app()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        room_dir = root / "room"
        room_dir.mkdir()
        calib = {
            "focal_px": 1703.0, "k1": -0.21, "k2": 0.05,
            "deg_per_step_pan": 0.0857, "deg_per_step_tilt": 0.0821,
            "level_tilt": 716, "roll_deg": 0.4,
        }
        (room_dir / "room.json").write_text(json.dumps({
            "version": 1, "calib": calib, "floor_height_m": 0.81, "ceiling_m": 2.6,
            "outline": [], "walls": [], "objects": [],
            "mount_offset_deg": [0.0, 0.0, 0.0],
            "textures": {"photo": "room_photo.jpg"},
        }))
        (room_dir / "room_photo.jpg").write_bytes(b"\xff\xd8\xff\xe0tex")
        db_path = str(root / "petcam.db")
        con = sqlite3.connect(db_path)
        con.executescript(
            "CREATE TABLE obs(ts REAL, score REAL, person REAL, box TEXT, motion REAL, present INT, moving INT);"
            "CREATE TABLE track(ts REAL, pan INT, tilt INT, act TEXT, weak INT);"
        )
        t0 = time.time() - 120.0
        for k in range(0, 20, 2):
            con.execute("INSERT INTO track VALUES(?,?,?,?,?)", (t0 + k, 1850, 600, "", 0))
        con.execute("INSERT INTO obs VALUES(?,?,?,?,?,?,?)", (t0 + 10, 0.9, 0, json.dumps([0.4, 0.5, 0.6, 0.8]), 0, 1, 0))
        con.commit()
        con.close()

        has_numpy = importlib.util.find_spec("numpy") is not None
        fake_roomapi = None
        if not has_numpy:
            fake_roomapi = types.ModuleType("roomapi")
            fake_roomapi.info = lambda: {"available": True, "version": 1}
            fake_roomapi.texture = lambda f: str(room_dir / "room_photo.jpg") if f == "room_photo.jpg" else None
            fake_roomapi.positions = lambda c, since, until: [[t0 + 10, 0.0, 1.5, 0, 1.5, 0]]
            fake_roomapi.camera_poses = lambda c, since, until: [[round(since, 1), 1850, 600]]

        self.assertTrue(hasattr(app, "_roomapi"), "app._roomapi() lazy helper must exist")
        prev_room_mod = sys.modules.get("roomapi")
        if fake_roomapi is not None:
            sys.modules["roomapi"] = fake_roomapi
        try:
            with patch.object(app, "DB_PATH", db_path), \
                 patch.object(app, "STATE_DIR", str(root)), \
                 patch.object(app, "usage"), \
                 patch.object(app.Handler, "authed", return_value=True), \
                 patch.object(app.Handler, "device", return_value={"id": "d1"}), \
                 patch.object(app.Handler, "session_headers", return_value={}):
                if has_numpy:
                    import roomapi  # noqa: E402
                    p_ctx = patch.object(roomapi, "ROOM_DIR", str(room_dir))
                    p_ctx.start()
                    self.addCleanup(p_ctx.stop)
                    roomapi._cache.update(mtime=None, doc=None, cam=None)
                srv = app.AppServer(("127.0.0.1", 0), app.Handler)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                self.addCleanup(srv.shutdown)
                self.addCleanup(srv.server_close)
                base = f"http://127.0.0.1:{srv.server_address[1]}"

                with urllib.request.urlopen(base + "/api/room") as r:
                    info = json.loads(r.read())
                self.assertTrue(info.get("available"))
                with urllib.request.urlopen(base + "/api/room/tex?f=room_photo.jpg") as r:
                    self.assertEqual(r.read(), b"\xff\xd8\xff\xe0tex")
                with urllib.request.urlopen(f"{base}/api/room/positions?since={t0}&until={t0 + 100}") as r:
                    pos = json.loads(r.read())
                self.assertEqual(len(pos["rows"]), 1)
                self.assertEqual(len(pos["poses"]), 1)
        finally:
            if fake_roomapi is not None:
                if prev_room_mod is None:
                    sys.modules.pop("roomapi", None)
                else:
                    sys.modules["roomapi"] = prev_room_mod

    def test_healthz_and_auth_skip_petconf_refresh(self):
        app = _import_app()
        with patch.object(app.petconf, "refresh") as refresh_spy, \
             patch.object(app, "usage"), \
             patch.object(app.Handler, "authed", return_value=True):
            srv = app.AppServer(("127.0.0.1", 0), app.Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(srv.shutdown)
            self.addCleanup(srv.server_close)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            with urllib.request.urlopen(base + "/healthz") as r:
                self.assertEqual(r.status, 200)
            with urllib.request.urlopen(base + "/auth") as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(refresh_spy.call_count, 0)
            with urllib.request.urlopen(base + "/api/version") as r:
                self.assertEqual(r.status, 200)
            self.assertGreaterEqual(refresh_spy.call_count, 1)


class AppCachingTests(unittest.TestCase):
    def test_motor_params_returns_stale_cache_immediately_with_single_flight_refresh(self):
        app = _import_app()
        old_val = {"steps_pan": 3700, "steps_tilt": 1000}
        new_val = {"steps_pan": 3800, "steps_tilt": 1050}
        saved = dict(app._params)
        self.addCleanup(lambda: app._params.update(saved))

        app._params["v"] = old_val
        app._params["t"] = time.time() - 4000

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        calls = []

        def slow_cam_get(path, query=None):
            calls.append(path)
            started.set()
            release.wait(timeout=3.0)
            return new_val

        orig_refresh = getattr(app, "_refresh_motor_params", None)
        results = []
        errors = []

        def worker():
            try:
                results.append(app.motor_params())
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        with patch.object(app, "cam_get", side_effect=slow_cam_get):
            if orig_refresh is not None:
                def wrapped_refresh():
                    try:
                        orig_refresh()
                    finally:
                        finished.set()
                patch_ctx = patch.object(app, "_refresh_motor_params", side_effect=wrapped_refresh)
                patch_ctx.start()
                self.addCleanup(patch_ctx.stop)

            t0 = time.monotonic()
            threads = [threading.Thread(target=worker) for _ in range(5)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=0.5)
            elapsed = time.monotonic() - t0

            self.assertFalse(errors, errors)
            self.assertEqual(len(results), 5)
            self.assertLess(elapsed, 0.5, f"motor_params blocked on stale refresh ({elapsed:.2f}s)")
            self.assertTrue(all(r == old_val for r in results))
            self.assertTrue(started.wait(timeout=1.0), "background refresh never started")
            self.assertEqual(len(calls), 1, f"expected single-flight cam_get, saw {len(calls)}")

            release.set()
            if orig_refresh is not None:
                self.assertTrue(finished.wait(timeout=1.5))
            else:
                time.sleep(0.05)

            self.assertEqual(app.motor_params(), new_val)
            self.assertEqual(len(calls), 1, "fresh cache must not re-fetch cam_get")

    def test_day_report_short_ttl_cache_and_invalidation(self):
        app = _import_app()
        self.assertTrue(hasattr(app, "_clear_day_cache"), "app._clear_day_cache() must exist")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db1 = str(root / "db1.db")
        db2 = str(root / "db2.db")

        def make_db(path, add_data=True):
            con = sqlite3.connect(path)
            con.row_factory = sqlite3.Row
            con.executescript(
                "PRAGMA journal_mode=WAL;"
                "CREATE TABLE minute(ts INTEGER PRIMARY KEY, n INT, present INT, moving INT, "
                "person INT, motion REAL, noise_db REAL, sounds INT, snap TEXT);"
                "CREATE TABLE obs(ts REAL, score REAL, moving INT);"
                "CREATE INDEX obs_ts ON obs(ts);"
                "CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT, "
                "clip TEXT, thumb TEXT, label TEXT, labelled_by TEXT);"
                "CREATE INDEX events_ts ON events(ts);"
                "CREATE TABLE usage(ts REAL, device TEXT, kind TEXT, name TEXT, ms REAL, ok INT, detail TEXT);"
            )
            if add_data:
                con.execute("INSERT INTO minute VALUES(60, 2, 2, 0, 0, 0, NULL, 0, NULL)")
                con.execute("INSERT INTO obs VALUES(61, 0.9, 0), (64, 0.9, 0)")
                con.execute("INSERT INTO events(id, ts, kind, detail) VALUES(1, 100, 'barking', '{}')")
            con.commit()
            return con

        c1 = make_db(db1, True)
        self.addCleanup(c1.close)
        c2 = make_db(db2, False)
        self.addCleanup(c2.close)

        app._clear_day_cache()
        self.addCleanup(app._clear_day_cache)

        mono_now = [1000.0]
        with patch.object(app, "DB_PATH", db1), \
             patch.object(app, "STATE_DIR", str(root)), \
             patch.object(app, "day_bounds", return_value=("2026-01-01", 0.0, 86400.0)), \
             patch.object(app.time, "monotonic", side_effect=lambda: mono_now[0]), \
             patch.object(app, "activity_rows", wraps=app.activity_rows) as act_spy:
            first = app.day_report("2026-01-01")
            second = app.day_report("2026-01-01")
            self.assertEqual(first, second)
            self.assertEqual(act_spy.call_count, 1, "repeated day_report within 10 s must avoid obs scan")

            # Mutating returned dict must not poison the cache.
            first["events"].clear()
            third = app.day_report("2026-01-01")
            self.assertEqual(len(third["events"]), 1)

            # Writing usage telemetry must not force an obs re-scan.
            c1.execute("INSERT INTO usage VALUES(500, 'd1', 'api', 'GET /api/state', 5.0, 1, NULL)")
            c1.commit()
            _ = app.day_report("2026-01-01")
            self.assertEqual(act_spy.call_count, 1, "usage writes must not trigger repeated full obs scans")

            # Inserting a new event into DB must be seen immediately (zero staleness in tests).
            c1.execute("INSERT INTO events(id, ts, kind, detail) VALUES(2, 200, 'active', '{}')")
            c1.commit()
            fourth = app.day_report("2026-01-01")
            self.assertEqual(len(fourth["events"]), 2)
            count_after_insert = act_spy.call_count

            # label_event() invalidates the cache immediately.
            app.label_event(1, "yes", "d1")
            fifth = app.day_report("2026-01-01")
            ev1 = next(e for e in fifth["events"] if e["id"] == 1)
            self.assertEqual(ev1["label"], "yes")
            self.assertGreater(act_spy.call_count, count_after_insert)

            # _clear_day_cache() invalidates the cache.
            before_clear = act_spy.call_count
            app._clear_day_cache()
            _ = app.day_report("2026-01-01")
            self.assertEqual(act_spy.call_count, before_clear + 1)

            # Explicit con bypasses the cache.
            _ = app.day_report("2026-01-01", con=c1)
            self.assertEqual(act_spy.call_count, before_clear + 2)

            # TTL expiry (> 10.0 s) refreshes.
            mono_now[0] += 10.5
            _ = app.day_report("2026-01-01")
            self.assertEqual(act_spy.call_count, before_clear + 3)

            # Switching app.DB_PATH never collides with previous DB.
            with patch.object(app, "DB_PATH", db2):
                other = app.day_report("2026-01-01")
                self.assertEqual(other["events"], [])
                self.assertEqual(other["minutes_recorded"], 0)

    def test_device_cookie_cache_ttl_and_single_seen_update(self):
        app = _import_app()
        self.assertGreaterEqual(app.DEV_CACHE_TTL, 15.0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "petcam.db")
        with patch.object(app, "DB_PATH", db_path):
            app.init_auth_db()
            tok = app.new_device("Phone", "127.0.0.1", "iPhone")
            cookie = f"{app.DEVICE_COOKIE}={tok}"
            app._clear_dev_cache()
            app._seen_cache.clear()

            update_calls = []
            orig_dbc = app.dbc
            barrier = threading.Barrier(4)

            class SpyCon:
                def __init__(self, inner):
                    self.inner = inner

                def execute(self, sql, params=()):
                    if "UPDATE devices SET last_seen" in sql:
                        update_calls.append(1)
                    return self.inner.execute(sql, params)

                def close(self):
                    self.inner.close()

            def wrapped_dbc():
                barrier.wait(timeout=2.0)
                return SpyCon(orig_dbc())

            with patch.object(app, "dbc", side_effect=wrapped_dbc):
                threads = [threading.Thread(target=app.device_from_cookie, args=(cookie, "127.0.0.1")) for _ in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=3.0)

            self.assertEqual(len(update_calls), 1, f"expected 1 cold last_seen UPDATE, got {len(update_calls)}")


def _run_live_js(scenario):
    src = HTML.read_text()
    section = src[src.index("let pc = null"):src.index("function showSound(")]
    code = r'''
let now = 100000, intervals = [], timers = [], events = [];
Date.now = () => now;
const performance = { now: () => now - 100000 };
const els = {};
class El {
  constructor(id) {
    this.id = id;
    this.currentTime = 0; this.readyState = 0; this.paused = false; this.srcObject = null;
    this.textContent = ""; this.attrs = {}; this.classes = new Set(["hidden"]);
    this.classList = {
      toggle: (k, on) => on ? this.classes.add(k) : this.classes.delete(k),
      add: k => this.classes.add(k),
      remove: k => this.classes.delete(k),
    };
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] || null; }
  removeAttribute(k) { delete this.attrs[k]; }
  set src(v) { this.attrs.src = String(v); }
  get src() { return this.attrs.src || ""; }
  play() { return Promise.resolve(); }
}
const $ = id => els[id] || (els[id] = new El(id));
const document = { hidden: false, getElementById: id => $(id), addEventListener: () => {} };
const listeners = {};
const window = { addEventListener: (name, fn) => { listeners[name] = fn; } };
const location = { href: "https://camera.invalid/" };
const track = (name, detail, ms) => events.push({ name, detail: detail || {}, ms });
const setInterval = (fn) => { intervals.push(fn); return intervals.length; };
const setTimeout = (fn, ms) => { timers.push({ fn, ms, live: true }); return timers.length; };
const clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].live = false; };
let fetch = async (url, opts = {}) => {
  if (opts.method === "DELETE") return {};
  return { status: 201, headers: { get: () => "/cam/whep/1" }, text: async () => "answer" };
};
const peers = [];
class RTCPeerConnection {
  constructor() { this.connectionState = "new"; this.iceGatheringState = "complete"; peers.push(this); }
  addTransceiver() {}
  async createOffer() { return { sdp: "offer" }; }
  async setLocalDescription(d) { this.localDescription = d; }
  async setRemoteDescription() { this.connectionState = "connected"; this.onconnectionstatechange(); }
  close() { this.connectionState = "closed"; }
}
''' + section + r'''
privacyBlocksLive = false;
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
const tick = (ms) => { now += ms; intervals.forEach(fn => fn()); };
(async () => {
''' + scenario + r'''
})().catch(e => { console.error(e.stack); process.exit(1); });
'''
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=15)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class IndexResilienceTests(unittest.TestCase):
    def test_kick_play_ignores_abort_error_and_retired_peers_while_keeping_not_allowed(self):
        # 1. AbortError on active peer (e.g. srcObject replaced or stopLive) records 0 live_play_refused and never fakes prompt.
        abort_res = _run_live_js('''
const v = $("live");
v.play = () => Promise.reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
await startLive(); await flush();
peers[0].ontrack({ streams: [{}] });
await flush();
console.log(JSON.stringify({
  refused: events.filter(e => e.name === "live_play_refused"),
  conn: $("conn").textContent,
  playRefused,
}));
''')
        self.assertEqual(abort_res["refused"], [])
        self.assertNotEqual(abort_res["conn"], "Tap to start the video")
        self.assertFalse(abort_res["playRefused"])

        # 2. NotAllowedError on active peer still records once and prompts user.
        not_allowed_res = _run_live_js('''
const v = $("live");
v.readyState = 4; v.paused = true;
v.play = () => Promise.reject(Object.assign(new Error("blocked"), { name: "NotAllowedError" }));
await startLive(); await flush();
peers[0].ontrack({ streams: [{}] });
await flush();
kickPlay(v);
await flush();
console.log(JSON.stringify({
  refused: events.filter(e => e.name === "live_play_refused"),
  conn: $("conn").textContent,
  playRefused,
}));
''')
        self.assertEqual(len(not_allowed_res["refused"]), 1)
        self.assertEqual(not_allowed_res["conn"], "Tap to start the video")
        self.assertTrue(not_allowed_res["playRefused"])

        # 3. Late NotAllowedError rejection from a retired peer after startLive() replaced pc must be ignored.
        retired_res = _run_live_js('''
const v = $("live");
let rejectOld;
v.play = () => new Promise((_, rej) => { rejectOld = rej; });
await startLive(); await flush();
peers[0].ontrack({ streams: [{}] });
v.play = () => Promise.resolve();
await startLive(); await flush();
rejectOld(Object.assign(new Error("blocked"), { name: "NotAllowedError" }));
await flush();
console.log(JSON.stringify({
  refused: events.filter(e => e.name === "live_play_refused"),
  conn: $("conn").textContent,
  playRefused,
}));
''')
        self.assertEqual(retired_res["refused"], [])
        self.assertNotEqual(retired_res["conn"], "Tap to start the video")
        self.assertFalse(retired_res["playRefused"])

    def test_show_preview_refreshes_after_interval_and_recovers_from_onerror(self):
        res = _run_live_js('''
const img = $("live-poster");
const srcs = [];
showPreview();
srcs.push({ t: now, src: img.getAttribute("src"), hidden: img.classes.has("hidden") });
img.onerror();
srcs.push({ t: now, afterErrorHidden: img.classes.has("hidden") });

// Before 2500 ms: should not refresh yet.
now += 1000;
showPreview();
srcs.push({ t: now, src: img.getAttribute("src") });

// At >= 2500 ms after prior error finished: refreshes src and unhides on load.
now += 1500;
showPreview();
srcs.push({ t: now, src: img.getAttribute("src") });
img.onload();
srcs.push({ t: now, afterLoadHidden: img.classes.has("hidden") });

// Subsequent call >= 2500 ms while !liveFirst refreshes again.
now += 2500;
showPreview();
srcs.push({ t: now, src: img.getAttribute("src") });

// While prior load is still pending (onload not called yet), repeated call does not clobber src.
now += 3000;
showPreview();
srcs.push({ t: now, pendingSrc: img.getAttribute("src") });

console.log(JSON.stringify(srcs));
''')
        self.assertEqual(res[0]["src"], "/api/preview.jpg?t=100000")
        self.assertTrue(res[1]["afterErrorHidden"])
        self.assertEqual(res[2]["src"], "/api/preview.jpg?t=100000")
        self.assertEqual(res[3]["src"], "/api/preview.jpg?t=102500")
        self.assertFalse(res[4]["afterLoadHidden"], "poster stayed permanently hidden after initial onerror")
        self.assertEqual(res[5]["src"], "/api/preview.jpg?t=105000")
        self.assertEqual(res[6]["pendingSrc"], "/api/preview.jpg?t=105000")

        # Also check the 2 s interval refreshes #live-poster while !liveFirst even before 15 s timeout.
        interval_res = _run_live_js('''
const img = $("live-poster");
await startLive(); await flush();
const s1 = img.getAttribute("src");
img.onload();
tick(2000);
const s2 = img.getAttribute("src");
tick(2000);
const s3 = img.getAttribute("src");
console.log(JSON.stringify({ s1, s2, s3, peers: peers.length }));
''')
        self.assertEqual(interval_res["peers"], 1)
        self.assertEqual(interval_res["s1"], "/api/preview.jpg?t=100000")
        self.assertEqual(interval_res["s2"], "/api/preview.jpg?t=100000")
        self.assertEqual(interval_res["s3"], "/api/preview.jpg?t=104000")

    def test_refresh_trace_deferred_until_live_first_or_fallback(self):
        src = HTML.read_text()
        boot_line = src[src.index('setTimeout(() => { if (!document.hidden) { refreshCam();'):]
        first_chunk = boot_line.splitlines()[0]
        self.assertNotIn("refreshTrace()", first_chunk, "400 ms boot timer must not eagerly fetch /api/day")

        # Verify onplaying triggers refreshTrace when defined, and 2500 ms fallback exists.
        res = _run_live_js('''
let traceCalls = 0;
globalThis.refreshTrace = () => { traceCalls++; };
await startLive(); await flush();
const beforePlay = traceCalls;
$("live").onplaying();
console.log(JSON.stringify({ beforePlay, afterPlay: traceCalls }));
''')
        self.assertEqual(res, {"beforePlay": 0, "afterPlay": 1})
        self.assertRegex(src, r"setTimeout\(\(\)\s*=>\s*\{[^}]*refreshTrace\(\)[^}]*\},\s*2500\s*\)")


if __name__ == "__main__":
    unittest.main()
