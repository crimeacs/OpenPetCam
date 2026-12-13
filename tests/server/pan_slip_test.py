"""Pan slip: the motor's step count moves but the head does not turn (a snagged cable can hold it), so a search stop
shows the previous view while the motor says it looked somewhere new. Such a stop must not count as a searched view,
its motor pose must not place anything in the room, and the slip is counted (live.json) and logged (a 'pan_slip'
event). No extra motor move is made for it. Synthetic room, fixed seed.
  python3 tests/server/pan_slip_test.py
"""
import json
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
sys.path.insert(0, "/opt/petcam")
import numpy as np  # noqa: E402
import watch  # noqa: E402
import tracker as T  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

FW = 733                                        # pan steps per frame width
rng = np.random.default_rng(1213)
pano = Image.fromarray((rng.random((36, 600)) * 255).astype(np.uint8)).resize((6000, 360), Image.BICUBIC).convert("RGB")
d = ImageDraw.Draw(pano)
for k in range(60):                             # furniture edges: a room has structure, not only smooth noise
    x = int(rng.integers(0, 5900))
    d.rectangle([x, int(rng.integers(0, 200)), x + int(rng.integers(20, 120)), 360], fill=tuple(int(v) for v in rng.integers(0, 255, 3)))


def view(pan, gain=1.0):
    """The picture with the head at motor pan `pan` (one frame = 640 px = FW steps)."""
    x = int(pan / FW * 640)
    img = pano.crop((x, 0, x + 640, 360))
    if gain != 1.0:                             # the exposure changes between two frames of the same view
        img = Image.fromarray(np.clip(np.asarray(img, dtype=np.float32) * gain, 0, 255).astype(np.uint8))
    return img


class Cam:
    def __init__(self):
        self.pos, self.motor_calls = (1220, 612), 0

    def position(self):
        return self.pos

    def frame_steps(self):
        return (FW, 424)

    def goto(self, *a):
        self.motor_calls += 1

    aim = goto


watch.SEARCHES = tempfile.mkdtemp()
w = watch.Watch.__new__(watch.Watch)
w.search_rec = None
cam = Cam()
clock = [100.0]
w.tracker = T.Tracker(cam, lambda after: None, lambda: clock[0])
w.tracker.searching = True


def stop(pos, img):
    """The tracker moved (last_move changes) and the watcher judges the first settled frame of the new stop."""
    clock[0] += 5.0
    w.tracker.last_move = clock[0]
    cam.pos = pos
    w.record_search_frame(img, [], None, settled=True)


w.record_search_frame(view(1220), [], None, settled=True)      # the view the search started in
stop((1938, 825), view(1220, gain=0.8))                        # motor moved 718 steps, picture did not: a slip
slipped_move = w.tracker.last_move
assert not hasattr(w.tracker, "pose_trusted") or not w.tracker.pose_trusted(), "pose trusted right after a slip"
stop((2661, 825), view(2661))                                  # a real move: the picture changed
assert not hasattr(w.tracker, "pose_trusted") or w.tracker.pose_trusted(), "the next real move must restore trust"
stop((3061, 825), view(3061))                                  # a real 400-step move inside the frame: shifted picture
stop((3061, 600), view(3061))                                  # a tilt-only move: not judged (no pan)

con = sqlite3.connect(":memory:")
con.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT, thumb BLOB)")
result = "search (out of sight 46 s): not found on 3 rows" + w.tracker.slip_note() if hasattr(w.tracker, "slip_note") \
    else "search (out of sight 46 s): not found on 3 rows"
try:
    w.save_search_evidence(result, asked=False, con=con)
except TypeError:                                               # before this change: no event connection
    w.save_search_evidence(result, asked=False)
(sd,) = [dp for dp, _, fs in os.walk(watch.SEARCHES) if "search.json" in fs]
meta = json.load(open(os.path.join(sd, "search.json")))
pos = [f["pos"] for f in meta["frames"]]

# The core: the slipped stop is not recorded as a view the search looked at.
assert pos == [[1220, 612], None, [2661, 825], [3061, 825], [3061, 600]], f"slipped stop counted as searched: {pos}"
assert meta["searched"] == [[1220, 612], [2661, 825], [3061, 825], [3061, 600]], meta.get("searched")
f1 = meta["frames"][1]
assert f1["motor_pos"] == [1938, 825] and f1["slip"]["slip"] is True and f1["slip"]["from"] == [1220, 612], f1
assert not any(f.get("slip") for f in meta["frames"][2:]), "a real move was flagged as a slip"
assert meta["slips"] == 1 and meta["slip_checked"] == 3, (meta["slips"], meta["slip_checked"])

# Counted for live.json, logged as an event, said in the result, and no motor move was added.
assert w.pan_slips["n"] == 1 and w.pan_slips["moves"] == 3 and w.pan_slips["last_t"], w.pan_slips
rows = con.execute("SELECT detail FROM events WHERE kind='pan_slip'").fetchall()
assert len(rows) == 1 and json.loads(rows[0][0])["to"] == [1938, 825], rows
assert w.tracker.search_slips == 1 and "did not turn the camera" in result, result
assert w.tracker.slip_move == slipped_move
assert cam.motor_calls == 0, "the slip check must never move the motor"

# A sighting at a slipped stop is not placed in the room by the motor pose (cross-look confirmation uses it).
t2 = T.Tracker(cam, lambda after: None, lambda: clock[0])
t2.searching, t2.search_t0, t2.search_hits = True, None, []
box = T.VerifiedBox([0.4, 0.4, 0.5, 0.6], 0.99) if hasattr(T, "VerifiedBox") else type("B", (list,), {"p": 0.99})([0.4, 0.4, 0.5, 0.6])
t2.find_pet = lambda after: box
t2.last_move = 7.0
t2.note_slip()
t2.look(frames=1, need=2)
assert t2.search_hits == [], t2.search_hits
t2.last_move = 8.0                                             # the next move: the pose counts again
t2.look(frames=1, need=2)
assert len(t2.search_hits) == 1, t2.search_hits

# Flat pictures (dark, blown out) and small moves cannot be judged; the check never raises.
assert watch.move_signature(Image.new("RGB", (640, 360), (20, 20, 20))) is None
s = watch.move_signature(view(1220))
assert watch.pan_slip(s, s, 100, FW) is None and watch.pan_slip(None, s, 900, FW) is None
assert watch.pan_slip(s, s, 900, FW)["slip"] is True
w.check_pan_slip({}, None, None)                               # bad input is logged, not raised
print("pan slip: a stop whose picture did not change is not a searched view, its pose is not used, it is counted "
      "and logged, and no motor move is added")
