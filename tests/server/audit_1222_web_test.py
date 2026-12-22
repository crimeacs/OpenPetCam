"""Regressions found in the 2026-12-22 audit: request bodies that became another user's request, alerts sent again
or lost, phone races (microphone, days, failed cancel) and the nightly frame scan starting over."""
import contextlib
import copy
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from PIL import Image

ROOT = Path(os.environ.get("AUDIT_ROOT") or Path(__file__).resolve().parents[2])
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
os.environ.setdefault("PETCAM_CONFIG", str(ROOT / "config/site.env.example"))
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "tools")]
import alert  # noqa: E402
import app  # noqa: E402

HTML = (ROOT / "server/index.html").read_text()


class Connections(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (mock.patch.multiple(app, DB_PATH=f"{tmp.name}/petcam.db", STATE_DIR=tmp.name),
                  mock.patch.object(app.time, "sleep", lambda s, real=time.sleep: real(min(s, .02))),
                  mock.patch.object(app, "usage", lambda *a, **k: None), mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)
        with contextlib.closing(app.dbc()) as con:
            con.executescript("""
              CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, name TEXT, token_hash TEXT, created REAL,
                last_seen REAL, last_ip TEXT, ua TEXT, revoked INT DEFAULT 0);
              CREATE TABLE IF NOT EXISTS push_subs(endpoint TEXT PRIMARY KEY, device_id TEXT, sub TEXT, prefs TEXT, created REAL);""")
        self.cookie = app.device_cookie(app.new_device("Phone", "127.0.0.1", "test")).split(";")[0]
        self.server = app.AppServer(("127.0.0.1", 0), app.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def devices(self):
        with contextlib.closing(app.dbc()) as con:
            return con.execute("SELECT count(*) FROM devices WHERE revoked=0").fetchone()[0]

    def exchange(self, first):
        """An anonymous request, then the owner's, on one pooled connection (what Caddy does)."""
        owner = f"GET /healthz HTTP/1.1\r\nHost: x\r\nCookie: {self.cookie}\r\nConnection: close\r\n\r\n".encode()
        with socket.create_connection(self.server.server_address, timeout=5) as s:
            s.sendall(first)
            time.sleep(.1)
            with contextlib.suppress(OSError):
                s.sendall(owner)
            out = b""
            with contextlib.suppress(OSError):
                while chunk := s.recv(65536):
                    out += chunk
        time.sleep(.1)
        return out

    def test_unread_bodies_never_become_the_next_request(self):
        smuggled = b"POST /logout HTTP/1.1\r\nX-Junk: "
        pad = b"a" * 10_001
        chunk = b"%x\r\n%s\r\n0\r\n\r\n" % (len(smuggled), smuggled)
        cases = {
            "too large": b"POST /login HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % (len(pad) + len(smuggled)) + pad + smuggled,
            "GET with a body": b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(smuggled) + smuggled,
            "chunked": b"POST /login HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n" + chunk,
            "bad length": b"POST /login HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n" + smuggled,
        }
        for name, first in cases.items():
            with self.subTest(name):
                with contextlib.closing(app.dbc()) as con:      # each case on its own: signed in again
                    con.execute("UPDATE devices SET revoked=0")
                    con.commit()
                app._clear_dev_cache()
                out = self.exchange(first)
                self.assertEqual(self.devices(), 1, "an anonymous body signed the owner's phone out")
                self.assertEqual(out.count(b"HTTP/1.1 "), 1, "the connection must end after the unread body")
                self.assertIn(b"Connection: close", out)

    def test_plain_requests_still_share_a_connection(self):
        out = self.exchange(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertEqual(out.count(b"HTTP/1.1 200"), 2)

    def post(self, path, body):
        import http.client
        c = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        c.request("POST", path, body, {"Content-Type": "application/json", "Cookie": self.cookie})
        r = c.getresponse()
        return r.status, r.read()

    def test_a_report_with_long_error_stacks_is_accepted(self):
        body = json.dumps({"note": "n", "client": {"recent_errors": ["x" * 2000] * 10}})
        with mock.patch.object(app, "file_report", lambda *a: {"id": "ok"}):
            self.assertEqual(self.post("/api/report", body)[0], 200)
        self.assertEqual(self.post("/api/settings", body)[0], 413)

    def test_a_removed_device_stops_receiving_live_status(self):
        with mock.patch.object(app, "live_payload", lambda: {"t": 1}), \
                mock.patch.object(app.time, "time", lambda base=time.time(), t0=time.monotonic(): base + 60 * (time.monotonic() - t0)):
            with socket.create_connection(self.server.server_address, timeout=4) as s:
                s.sendall(f"GET /api/live/stream HTTP/1.1\r\nHost: x\r\nCookie: {self.cookie}\r\n\r\n".encode())
                self.assertIn(b"200", s.recv(4096))
                app.revoke_device(self.cookie.split("=", 1)[1].split(".")[0])
                end = time.monotonic() + 3
                while time.monotonic() < end:
                    if not s.recv(65536):
                        return
        self.fail("still streaming to a removed device")

    def test_zone_drawn_before_the_camera_moved_is_refused(self):
        moved = Path(app.STATE_DIR) / "moved"
        moved.write_text("")
        with mock.patch.multiple(app, MOVED_FILE=str(moved), ZONES_FILE=f"{app.STATE_DIR}/zones.json",
                                 require_aligned=lambda: None, motor_status=lambda: ("0", 5, 6)):
            with self.assertRaises(app.Busy):
                app.add_zone("Bowl", "water", [0, 0, .5, .5], 30)
            os.utime(moved, (time.time() - 100,) * 2)
            self.assertEqual(app.add_zone("Bowl", "water", [0, 0, .5, .5], 30)[0]["pose"], [5, 6])


class Alerts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.state, self.sent, self.rows = tmp.name, {"seen_events": []}, [], []
        con = types.SimpleNamespace(execute=lambda *a: types.SimpleNamespace(fetchall=lambda: list(self.rows)), close=lambda: None)
        for p in (mock.patch.multiple(alert, STATE=tmp.name, REPORTS=tmp.name + "/r", load_state=lambda: copy.deepcopy(self.state),
                                      save_state=lambda st: setattr(self, "state", copy.deepcopy(st)), age=lambda p: None,
                                      check_capture_health=lambda st: False, db=lambda: con, log=lambda *a: None,
                                      send=lambda title, *a, **k: self.sent.append(title)),
                  mock.patch.dict(sys.modules, {"scheduled_sweep": types.SimpleNamespace(check=lambda: [])})):
            p.start()
            self.addCleanup(p.stop)

    def test_a_failing_summary_does_not_repeat_the_other_alerts(self):
        self.rows = [{"id": 1, "ts": time.time(), "kind": "barking", "detail": "{}"}]
        with mock.patch.object(alert, "daily_summary", side_effect=RuntimeError("database is locked")):
            for _ in range(3):
                with contextlib.suppress(RuntimeError):
                    alert.check()
        self.assertEqual(len([t for t in self.sent if "barking" in t]), 1)

    def test_an_incident_push_that_failed_is_tried_again_but_not_forever(self):
        st, tries = {}, []
        delivery = getattr(alert, "DELIVERY", {})

        def send(*a, **k):
            tries.append(1)
            delivery["failed"] = len(tries) < 3
        with mock.patch.object(alert, "send", send):
            for _ in range(6):
                alert.incident(st, "video", True, ("down", ""), ("up", ""))
            self.assertEqual(len(tries), 3)
            tries.clear()
            with mock.patch.object(alert, "send", lambda *a, **k: (tries.append(1), delivery.update(failed=True))):
                for _ in range(20):
                    alert.incident(st, "watch", True, ("down", ""), ("up", ""))
            self.assertEqual(len(tries), 5)

    def test_a_broken_update_is_not_repaired_by_the_next_check(self):
        def run(result, version_age):
            Path(self.dir, "update.json").write_text(json.dumps({"checked": time.time(), "result": result}))
            with mock.patch.object(alert, "daily_summary", lambda st: None), \
                    mock.patch.object(alert, "age", lambda p: version_age if str(p).endswith("VERSION") else None):
                alert.check()
        run("broken", 9e5)
        run("skipped", 9e5)
        self.assertFalse([t for t in self.sent if "fine again" in t])
        time.sleep(.05)
        run("up_to_date", 0.001)                               # an install wrote VERSION after the failure
        self.assertTrue([t for t in self.sent if "fine again" in t])


def node(js):
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


class Phone(unittest.TestCase):
    def test_two_quick_presses_leave_no_microphone_open(self):
        talk = re.search(r"// =+ push-to-talk =+\n(.*?)\ntalkBtns\.forEach\(\(b\) => \{", HTML, re.S).group(1)
        r = node(r'''
const el=()=>({textContent:"",muted:false,classList:{add(){},remove(){}}});const els={};const $=i=>els[i]??=el();
const document={querySelectorAll:()=>[]};let privacyBlocksLive=false;const PET={name:"Pet"};
let open=0;const allow=[];const navigator={mediaDevices:{getUserMedia:()=>new Promise(r=>allow.push(()=>{open++;r({getTracks:()=>[{stop(){open--}}]})}))}};
class MediaRecorder{static isTypeSupported(){return true}start(){this.state="recording"}stop(){this.state="inactive";this.onstop?.()}}
const window={MediaRecorder};let timers=0;const setInterval=()=>{timers++;return timers},clearInterval=()=>{};const fetch=async()=>({ok:true,json:async()=>({})});
''' + talk + r'''
(async()=>{const e={preventDefault(){},currentTarget:el()};
const a=talkDown(e);await talkUp();const b=talkDown(e);allow[0]();allow[1]();await a;await b;
const during=open;await talkUp();const after=open;cancelTalkForPrivacy();
console.log(JSON.stringify({during,after,timers,muted:$("live").muted}))})();''')
        self.assertEqual(r, {"during": 1, "after": 0, "timers": 1, "muted": False})

    def test_a_failed_stop_is_not_reported_as_stopped(self):
        click = re.search(r'\$\("find-btn"\)\.onclick = async \(\) => \{.*?^\};', HTML, re.S | re.M).group(0)
        r = node('const els={};const $=i=>els[i]??={dataset:{busy:"1"},textContent:""};let findPending=0;const cancelStick=()=>{},track=()=>{};'
                 'const api=async()=>{throw Error("offline")};' + click
                 + '$("find-btn").onclick().then(()=>console.log(JSON.stringify($("move-note").textContent)));')
        self.assertIn("offline", r)
        self.assertNotIn("Stopped looking", r)

    def test_a_slow_reply_never_shows_under_another_day(self):
        m = re.search(r"^(?:let daySeq.*?\n)?async function loadDay\(\) \{.*?^\}", HTML, re.S | re.M).group(0)
        r = node('const els={};const $=i=>els[i]??={};let today=null,dayOffset=-1;const shown=[];const renderDay=()=>shown.push(today&&today.day);'
                 'const dayString=o=>`2030-01-0${9+o}`;const wait=[];const api=p=>new Promise((ok,no)=>wait.push({p,ok,no}));' + m + '''
(async()=>{const a=loadDay();dayOffset=-2;const b=loadDay();wait[1].ok({day:"2030-01-07"});await b;wait[0].ok({day:"2030-01-08"});await a;
const c=loadDay();wait[2].no(Error("x"));await c;console.log(JSON.stringify(today&&today.day))})();''')
        self.assertEqual(r, "2030-01-07")


class NightlyScan(unittest.TestCase):
    def test_frames_without_a_crop_are_scanned_once_and_a_cut_off_run_keeps_its_work(self):
        import bootstrap_pet
        import detector
        seen = []

        class Det:
            def __init__(self, *a, **k):
                pass

            def detect(self, im, min_score=.1):
                seen.append(1)
                return []

        with tempfile.TemporaryDirectory() as d:
            day = Path(d, "frames/2026-11-16")
            day.mkdir(parents=True)
            for i in range(5):
                Image.new("RGB", (64, 36), (i, 120, 120)).save(day / f"10-0{i}.jpg")
            with mock.patch.multiple(bootstrap_pet, WORK=d, ssh=lambda *a, **k: ""), mock.patch.object(detector, "Detector", Det), \
                    mock.patch("builtins.print"):
                if hasattr(bootstrap_pet, "COLLECT_LIMIT_S"):
                    with mock.patch.object(bootstrap_pet, "COLLECT_LIMIT_S", -1):
                        bootstrap_pet.collect()                 # out of time: returns, nothing marked as done
                    self.assertEqual(len(seen), 0)
                bootstrap_pet.collect()
                bootstrap_pet.collect()
        self.assertEqual(len(seen), 5, "every kept frame is scanned again each night")


if __name__ == "__main__":
    unittest.main()
