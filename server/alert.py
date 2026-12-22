#!/usr/bin/env python3
"""petcam-alert: the absence alerter, run by a systemd timer every 3 minutes (separate from
petcam-watch on purpose, so a dead watcher still gets reported).

Checks: watcher heartbeat, video relay + recording freshness, and new events written by the
watcher (camera offline/back, picture frozen, barking, comings and goings). Sends iPhone/web
push notifications to every subscribed device whose preferences allow that kind.

  alert.py            run the checks once (what the timer does)
  alert.py --test ID  send a test notification to device ID
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time

sys.path.insert(0, "/opt/petcam")
import petconf  # noqa: E402

PET, APP = petconf.PET, petconf.APP_NAME

STATE = "/var/lib/petcam"
DB = f"{STATE}/petcam.db"
ALERT_STATE = f"{STATE}/alert_state.json"
HEARTBEAT = f"{STATE}/heartbeat"
VERSION = "/opt/petcam/VERSION"
RECORDINGS = "/var/lib/mediamtx/recordings/cam"
VAPID_KEY = "/etc/petcam/vapid_private.pem"
DEFAULT_CONTACT = "mailto:petcam@localhost"
PUSH_BACKOFF_BASE = 3600      # 1 h backoff after 401/403, doubled up to 24 h (skips pywebpush import)
PUSH_BACKOFF_MAX = 86400


def _vapid_contact(host=None):
    h = (getattr(petconf, "PUBLIC_HOST", "") if host is None else host or "").strip().rstrip("/")
    if not h:
        return DEFAULT_CONTACT
    netloc = h.split("://", 1)[-1].split("/", 1)[0].lower()
    if netloc in ("::1", "[::1]"):
        return DEFAULT_CONTACT
    bare = netloc[1:].split("]", 1)[0] if netloc.startswith("[") else netloc.split(":", 1)[0]
    if not bare or bare in ("localhost", "localhost.localdomain", "127.0.0.1", "::1"):
        return DEFAULT_CONTACT
    return h if h.startswith(("https://", "http://")) else f"https://{h}"


_INITIAL_CONTACT = CONTACT = _vapid_contact()


def vapid_contact():
    return CONTACT if CONTACT != _INITIAL_CONTACT else _vapid_contact()
BARK_EVERY = 30 * 60          # at most one barking alert per 30 minutes
INCIDENT_TRIES = 5
VIEW_EVERY = 60 * 60          # at most one "can't see the room" per hour
HOLD_REMIND = 4 * 3600        # a pan-alignment hold leaves the camera parked, perhaps at a wall: say so again
HOLD_REMINDERS = 3            # this many times at most, 08:00-22:00 only
DISTRESS_EVERY = 10 * 60      # whining / howling / growling: at most one alert per 10 minutes
SUMMARY_HOUR = 19             # daily summary at 7 pm local
WATCH_STALE = 120             # watcher heartbeat older than this = watcher down / camera unreachable
AUTOPILOT_HEARTBEAT = f"{STATE}/autopilot_ok"  # touched by tools/autopilot.py on the owner's computer
AUTOPILOT_STALE = 36 * 3600   # nightly job: alert after a day and a half without one
PRUNE_HEARTBEAT = f"{STATE}/prune_ok"   # watch.py's bounded retention pass, every clipmedia.PRUNE_EVERY (600 s)
PRUNE_STALE = 3 * 600                   # three missed passes: the pruning stopped (or the disk is too full to write)
REPORT_UNANSWERED = 6 * 3600  # a report the report agent hasn't answered in this long = agent not running
REPORTS = f"{STATE}/reports"
RECORDING_STALE = 180         # newest recording segment older than this = video relay stuck
PRIVACY = f"{STATE}/privacy"
PRIVACY_RESUME_GRACE = 90     # the capture process deliberately restarts on resume


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def db():
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    con.execute("PRAGMA busy_timeout=5000")
    con.row_factory = sqlite3.Row
    return con


def with_deadline(fn, seconds):
    box = {}

    def run():
        try:
            box["ok"] = fn()
        except Exception as e:  # noqa: BLE001
            box["err"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise TimeoutError(f"no answer within {seconds}s")
    if "err" in box:
        raise box["err"]
    return box.get("ok")


def _save_backoff(backoff):
    try:
        latest = load_state()
        latest["push_backoff"] = backoff
        save_state(latest)
    except OSError as e:
        log("alert state:", e)


DELIVERY = {"failed": False}   # did the last send() reach nobody because of a passing fault (not: nobody subscribed)?


def send(title, body, kind, tag=None, only_device=None):
    DELIVERY["failed"] = False
    con = db()
    try:
        rows = con.execute("SELECT * FROM push_subs").fetchall()
    except sqlite3.OperationalError:          # table not created yet (app not started)
        rows = []
    targets = [r for r in rows
               if (only_device is None or r["device_id"] == only_device)
               and (kind in ("test", "report") or json.loads(r["prefs"] or "{}").get(kind, False))]
    if not targets:
        con.close()
        log(f"'{title}': no subscribed device wants '{kind}'")
        return 0
    now_ts = time.time()
    st = load_state()
    backoff = dict(st.get("push_backoff") or {})
    dirty = False
    for r in targets:
        ep = r["endpoint"]
        if ep in backoff:
            created = float((r["created"] if hasattr(r, "keys") and "created" in r.keys() else 0) or 0)
            backed_at = backoff[ep].get("at")
            if kind == "test" or (backed_at is not None and created > float(backed_at)):
                backoff.pop(ep, None)
                dirty = True
    targets = [r for r in targets if now_ts >= float((backoff.get(r["endpoint"]) or {}).get("until", 0) or 0)]
    if not targets:
        con.close()
        if dirty:
            _save_backoff(backoff)
        log(f"'{title}': all subscribed device(s) in push backoff for '{kind}'")
        return 0
    # Imported only when there is someone to notify: pywebpush + cryptography cost ~8 s of CPU
    # to load on this box, which every 2 minutes would eat its whole CPU baseline.
    if "/opt/petcam/venv/lib" not in " ".join(sys.path):      # run by system python3 normally
        import glob
        sys.path[:0] = glob.glob("/opt/petcam/venv/lib/python3*/site-packages")
    from pywebpush import WebPushException, webpush

    sub_claim = vapid_contact()
    sent, passing = 0, False
    for r in targets:
        ep = r["endpoint"]
        payload = json.dumps({"title": title, "body": body, "tag": tag or kind, "url": "/"})
        try:
            with_deadline(lambda sub=json.loads(r["sub"]), payload=payload: webpush(
                sub, payload, vapid_private_key=VAPID_KEY, vapid_claims={"sub": sub_claim}, timeout=10, ttl=3600), 20)
            sent += 1
            if ep in backoff:
                backoff.pop(ep, None)
                dirty = True
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            log("push failed", code, str(e)[:120])
            passing = passing or code not in (401, 403, 404, 410)
            if code in (404, 410):            # subscription gone (app removed / permission revoked)
                con.execute("DELETE FROM push_subs WHERE endpoint=?", (ep,))
                if ep in backoff:
                    backoff.pop(ep, None)
                    dirty = True
            elif code in (401, 403):
                prev = backoff.get(ep) or {}
                fails = int(prev.get("fails", 0) or 0) + 1
                delay = min(PUSH_BACKOFF_MAX, PUSH_BACKOFF_BASE * (2 ** (fails - 1)))
                backoff[ep] = {"until": now_ts + delay, "fails": fails, "code": code, "at": now_ts}
                dirty = True
        except Exception as e:  # noqa: BLE001
            log("push error", type(e).__name__, str(e)[:120])
            passing = True
    con.close()
    DELIVERY["failed"] = passing and not sent
    if dirty:
        _save_backoff(backoff)
    log(f"sent '{title}' to {sent} device(s)")
    return sent


def load_state():
    try:
        with open(ALERT_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    parent = os.path.dirname(ALERT_STATE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = ALERT_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, ALERT_STATE)


def age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def newest_recording_age():
    """Seconds since the newest recording segment was written. petcam is in the mediamtx group
    (install.sh) so it can list the folder; MediaMTX's own /list API re-parses every segment
    and cost ~2.7 s of CPU per call on this box."""
    try:
        names = os.listdir(RECORDINGS)
    except OSError as e:
        log("recordings:", e)
        return None
    ages = [age(os.path.join(RECORDINGS, n)) for n in names]
    return min((a for a in ages if a is not None), default=None)


def incident(st, key, bad, down_msg, up_msg):
    """Alert once when a problem starts, once when it clears. A push that failed on the way is tried again on the
    next runs, up to INCIDENT_TRIES: "video stopped" must not be lost to one bad minute at the push service."""
    inc = st.setdefault("incidents", {})
    tries = st.setdefault("incident_tries", {})
    if bad and (key not in inc or key in tries):
        inc.setdefault(key, time.time())
        send(*down_msg, kind="camera", tag=key)
        n = tries.pop(key, 0) + 1
        if DELIVERY["failed"] and n < INCIDENT_TRIES:
            tries[key] = n
    elif not bad and key in inc:
        tries.pop(key, None)
        mins = round((time.time() - inc.pop(key)) / 60)
        send(up_msg[0], f"{up_msg[1]} (down about {mins} min)", kind="camera", tag=key)


def privacy_requested():
    try:
        with open(PRIVACY) as f:
            return f.read().strip() != "0"
    except FileNotFoundError:
        return False
    except OSError:
        return True


def check_capture_health(st):
    """Stopped recording is expected during privacy; its watcher must still be alive."""
    paused = privacy_requested()
    incidents = st.setdefault("incidents", {})
    hb = age(HEARTBEAT)
    if paused:
        # An intentional stop is not recovery from a previous capture incident.
        # Remove those incidents quietly instead of announcing that pictures are back.
        incidents.pop("video", None)
        incidents.pop("watch", None)
        st["privacy_paused"] = True
        st.pop("privacy_resume_until", None)
        incident(st, "privacy_watch", hb is None or hb > WATCH_STALE,
                 (f"{APP}: privacy monitor stopped responding", "The watcher heartbeat is missing while the camera is paused. Privacy remains requested."),
                 (f"{APP}: privacy monitor is running", "The watcher heartbeat is current; the camera remains paused"))
        return True

    incidents.pop("privacy_watch", None)
    if st.pop("privacy_paused", False):
        st["privacy_resume_until"] = time.time() + PRIVACY_RESUME_GRACE
    # A short pause can begin and end between timer runs. The flag's own write
    # time still gives that explicit resume its small startup grace.
    try:
        resumed_age = time.time() - os.path.getmtime(PRIVACY)
    except OSError:
        resumed_age = None
    grace = (time.time() < st.get("privacy_resume_until", 0)
             or resumed_age is not None and 0 <= resumed_age < PRIVACY_RESUME_GRACE)
    incident(st, "watch", hb is None or hb > WATCH_STALE,
             (f"{APP}: not getting pictures", "The camera or the watcher stopped responding. It will retry automatically."),
             (f"{APP} is back", "Pictures are coming in again"))
    if grace:
        incidents.pop("video", None)
    else:
        st.pop("privacy_resume_until", None)
        rec = newest_recording_age()
        fresh = rec is not None and rec <= RECORDING_STALE
        relay = True if fresh else subprocess.run(["systemctl", "is-active", "--quiet", "mediamtx"]).returncode == 0
        incident(st, "video", not relay or not fresh,
                 (f"{APP}: video stopped", "Live video and recording are not running."),
                 (f"{APP} video is back", "Live video and recording are running again"))
    return False


def check_disk(st):
    """2026-11-16 the disk filled and nobody was told. Page once when the retention pass goes silent (its heartbeat,
    once it has ever run, is older than PRUNE_STALE), and once while that pass reports free space under the watcher's
    DISK_MIN_FREE (clipmedia.min_free), i.e. while new clips and pictures are being skipped."""
    pa = age(PRUNE_HEARTBEAT)
    if pa is None:
        return
    incident(st, "prune", pa > PRUNE_STALE,
             (f"{APP}: old files are not being cleaned up", "The clean-up of old pictures and clips stopped, or the "
              "disk is too full to record it. The disk may fill up."),
             (f"{APP}: clean-up is running again", "Old pictures and clips are being removed on schedule"))
    try:
        with open(PRUNE_HEARTBEAT) as f:
            beat = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(beat, dict) or "disk_low" not in beat:
        return
    incident(st, "disk", bool(beat["disk_low"]),
             (f"{APP}: the server's disk is nearly full", f"{beat.get('free_mb')} MB free. New clips and pictures are "
              "paused; live view and detection keep working."),
             (f"{APP}: disk space is back", "New clips and pictures are being saved again"))


def check():
    st = load_state()
    paused = check_capture_health(st)
    # 3. The nightly self-improvement loop (runs on the owner's computer). Only once it has ever run.
    ap = age(AUTOPILOT_HEARTBEAT)
    if ap is not None:
        incident(st, "autopilot", ap > AUTOPILOT_STALE,
                 (f"{APP}: nightly check-up hasn't run", "The computer that retrains the pet detector hasn't checked in "
                  "for a day and a half. Is it asleep or off? Everything else keeps working."),
                 (f"{APP}: nightly check-up is back", "It ran again"))
    check_disk(st)
    # 3a. Scheduled sweeps (scheduled_sweep.py): one that failed, or has no result an hour after its time.
    try:
        import scheduled_sweep
        probs = scheduled_sweep.check()
    except Exception as e:  # noqa: BLE001 - a broken check must not stop the other alerts
        probs = [("sweep-check", f"check failed: {e}")]
    for tag, why in probs:
        key = f"sweep:{tag}"
        if key not in st.setdefault("sweep_alerted", {}):
            st["sweep_alerted"][key] = time.time()
            send(f"{APP}: scheduled sweep {tag}", why, kind="camera", tag=key)
    # 3b. Reports are answered by tools/report_agent.py within minutes while the owner's computer is
    #     awake. One left unanswered for 6 h means that loop is not running: say so once.
    waiting = []
    try:
        for rid in os.listdir(REPORTS):
            d = os.path.join(REPORTS, rid)
            if rid[:8].isdigit() and not os.path.exists(os.path.join(d, "reply.json")):
                a = age(os.path.join(d, "report.json"))
                if a is not None and REPORT_UNANSWERED < a < 14 * 86400:
                    waiting.append(rid)
    except OSError:
        pass
    incident(st, "reports", bool(waiting),
             (f"{APP}: your report is still waiting", f"{len(waiting)} report(s) not looked at for 6 h. The computer that "
              "answers them may be asleep or off."),
             (f"{APP}: reports are being answered again", "The report agent caught up"))
    # 3c. The super-agent's brain runs on the owner's computer; its tick heartbeats into agent.db. Silent for 6 h
    #     (computer asleep or off, or the loop broken): say so once.
    try:
        ac = sqlite3.connect(f"{STATE}/agent.db", timeout=5)
        row = ac.execute("SELECT ts FROM beats WHERE name='tick'").fetchone()
        ac.close()
        if row:
            incident(st, "agent", time.time() - row[0] > 6 * 3600,
                     (f"{APP}: the agent is paused", "Its computer hasn't checked in for 6 h (asleep or off?). Reports and goals wait until it is back."),
                     (f"{APP}: the agent is back", "It is working through what waited"))
    except sqlite3.Error:
        pass
    # The daily release check (server/update.py), once it has ever run: silence for 3 days, or a failed
    # update that could not roll back, pages.
    try:
        up = json.load(open(f"{STATE}/update.json"))
        # The next daily check overwrites "broken" with "skipped" or "up to date". Only an install repairs it.
        if up.get("result") == "broken":
            st["update_broken"] = up.get("checked", time.time())
        elif st.get("update_broken") and (age(VERSION) or 1e12) < time.time() - st["update_broken"]:
            st.pop("update_broken")
        incident(st, "update", time.time() - up.get("checked", 0) > 3 * 86400 or "update_broken" in st,
                 (f"{APP}: updates need a look", "The daily update check stopped, or an update could not undo itself. Run ./deploy.sh from your computer."),
                 (f"{APP}: updates are fine again", "The daily update check is running"))
    except (OSError, ValueError):
        pass
    # 4. New events from the watcher. Some are stamped earlier than they are written ("left" uses
    #    the last sighting, sounds their start), and SQLite reuses ids after deletes, so neither
    #    an id nor a time watermark is safe: re-read the last 30 min, skip (id, ts) already handled.
    con = db()
    first_run = "seen_events" not in st
    seen = set(map(tuple, st.get("seen_events", [])))
    rows = con.execute("SELECT * FROM events WHERE ts > ? ORDER BY ts", (time.time() - 1800,)).fetchall()
    con.close()
    for e in rows:
        key = (e["id"], round(e["ts"], 3))
        if key in seen:
            continue
        seen.add(key)
        if first_run or paused:                        # consume quietly; don't replay a privacy gap later
            continue
        d = json.loads(e["detail"] or "{}")
        when = time.strftime("%-I:%M %p", time.localtime(e["ts"]))
        if e["kind"] in ("barking", "dog_sound") and time.time() - st.get("last_bark", 0) > BARK_EVERY:
            st["last_bark"] = time.time()
            send(f"{PET} is barking", f"Barking at {when}. Tap to look.", kind="barking", tag="bark")
        elif e["kind"] in ("whining", "howling", "growling") and time.time() - st.get("last_distress", 0) > DISTRESS_EVERY:
            # Whining and howling can mean distress (e.g. separation), so they alert more readily.
            st["last_distress"] = time.time()
            send(f"{PET} is {e['kind']}", f"Heard at {when}. Tap to look and listen.", kind="barking", tag="distress")
        elif e["kind"] == "camera_frozen" and str(d.get("action", "")).startswith("restart streamer"):
            send(f"{APP}: video stopped, restarting it", "The camera's video service stopped responding; it is being restarted.", kind="camera", tag="heal")
        elif e["kind"] == "camera_frozen" and d.get("action") == "reboot camera":
            send(f"{APP} rebooted the camera", "The picture froze and restarting the encoder didn't help.", kind="camera")
        elif e["kind"] == "view_blocked":
            if time.time() - st.get("last_view_alert", 0) < VIEW_EVERY:
                continue
            st["last_view_alert"], st["view_alerted"] = time.time(), True
            send(f"{APP} can't see the room", "The picture has been blurry or blocked for 10 minutes. "
                 "The camera may have tipped over or be facing a wall.", kind="camera", tag="view")
        elif e["kind"] == "view_clear":
            if not st.pop("view_alerted", False):       # only ever the answer to a warning that was sent
                continue
            send(f"{APP} can see again", "The view looks normal again.", kind="camera", tag="view")
        elif e["kind"] == "appeared":
            send(f"{PET} is in view", f"Came into view at {when}", kind="comings", tag="comings")
        elif e["kind"] == "left":
            send(f"{PET} left the view", f"Last seen at {when}", kind="comings", tag="comings")
    st["seen_events"] = sorted(seen, key=lambda k: k[1])[-300:]
    pa_path = f"{STATE}/pan-alignment.json"
    if not paused and os.path.exists(pa_path):
        try:
            pa = json.load(open(pa_path))
            pa_state = pa.get("state")
        except (OSError, ValueError):
            pa_state = "failed"
        # 2026-12-21: the hold was announced once and then lasted 28 h with the camera facing a wall.
        last, reminders = st.get("pan_alignment_reminded") or [0, 0]
        new = st.get("pan_alignment_alerted") != pa_state
        due = (time.time() - last >= HOLD_REMIND and reminders < HOLD_REMINDERS
               and 8 <= time.localtime().tm_hour < 22)
        if pa_state in ("mismatch", "failed") and (new or due):
            st["pan_alignment_alerted"] = pa_state
            st["pan_alignment_reminded"] = [time.time(), 0 if new else reminders + 1]
            send(f"{APP}: pan alignment lost",
                 "Automatic movement is paused until you recalibrate the motors in Settings while beside the camera.",
                 kind="camera", tag="pan-alignment")
    elif not os.path.exists(pa_path):
        st.pop("pan_alignment_alerted", None)
        st.pop("pan_alignment_reminded", None)
    # Record what was sent BEFORE the summary: its query can fail or outlive the timer's 80 s limit, and then every
    # push above went out again on each run, every 3 minutes.
    finish(st)
    try:
        daily_summary(st)
    except Exception as e:  # noqa: BLE001 - no summary today; the alerts must go on
        log("daily summary:", type(e).__name__, e)
    finish(st)


def finish(st):
    st["last_run"] = time.time()
    disk_pb = load_state().get("push_backoff")
    if disk_pb is not None:
        st["push_backoff"] = disk_pb
    save_state(st)


def fmt_min(m):
    m = int(round(m))
    return f"{m} min" if m < 60 else (f"{m // 60}h {m % 60}m" if m % 60 else f"{m // 60}h")


def daily_summary(st):
    """Once a day at 7 pm local: the pet's day against its own normal (same numbers as the app)."""
    lt = time.localtime()
    today = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour < SUMMARY_HOUR or st.get("summary_day") == today:
        return
    st["summary_day"] = today
    finish(st)                                   # tried today, whatever happens next
    sys.path.insert(0, "/opt/petcam")
    import app                                   # stdlib only; reads the same SQLite as the web app
    w = app.wellbeing(today)
    m = w["today"]
    if m["minutes"] < 60:
        return
    parts = [f"In view {fmt_min(m['visible'])}", f"active {fmt_min(m['active'])}", f"longest nap {fmt_min(m['longest_rest'])}"]
    if m["water"] or m["food"]:
        parts.append(f"water ×{m['water']}, food ×{m['food']}")
    body = w["verdict"] + ". " + " · ".join(parts)
    if w.get("notes"):
        body += ". Note: " + "; ".join(w["notes"])
    send(f"{PET}'s day", body, kind="daily", tag="daily")

if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--test":
        n = send(APP, "Notifications are on. You'll hear from me if something needs you.", kind="test",
                 only_device=sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None)
        if not n:
            print("no subscribed device received it")
            sys.exit(1)
        print(f"sent to {n} device(s)")
    elif len(sys.argv) >= 4 and sys.argv[1] == "--notify":
        # Used by tools/autopilot.py: "--notify TITLE BODY [kind]"; kind defaults to camera.
        # "--notify TITLE BODY report DEVICE_ID": the report agent's reply, to the reporter's phone only.
        kind = sys.argv[4] if len(sys.argv) > 4 else "camera"
        n = send(sys.argv[2][:80], sys.argv[3][:300], kind=kind, tag="report" if kind == "report" else "autopilot",
                 only_device=(sys.argv[5] or None) if len(sys.argv) > 5 else None)
        print(f"sent to {n} device(s)")
    else:
        check()
