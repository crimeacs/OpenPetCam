"""Weak agree runs as a SHADOW only (server/tracker.py WEAK_AGREE_FLOOR): a search look logs what "one verified frame
plus a same-place sub-cut-off box in another frame of the look confirms" would have decided, next to the real result,
and never changes that result, the frames judged or the model calls. Settings "weak_agree": "shadow" (default) / "off".
Synthetic boxes shaped like two recorded looks: a dog on a rug verified on 1 of 4 frames (support 0.775), and jeans on
a chair (verified 0.851, support 0.591), which the rule would also confirm.
  python3 tests/server/weak_agree_shadow_test.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
os.environ.setdefault("PETCAM_SITE_ENV", os.path.join(HERE, "..", "..", "config", "site.env.example"))
import tracker as T  # noqa: E402
import watch  # noqa: E402


class Cam:
    def __init__(self):
        self.t, self.moves = 0.0, 0

    def position(self): return 2214, 501
    def limits(self): return 3700, 1000
    def frame_steps(self): return 733.0, 424.0
    def presets(self): return []
    def home(self): return 1850, 500
    def moved_at(self): return -1e9
    def busy(self): return False
    def stop(self): pass
    def wait_idle(self): return self.position()
    def sleep(self, s): self.t += s

    def goto(self, *a):
        self.moves += 1
    aim = goto


def vbox(b, p):
    return watch.VerifiedBox(b, p)


def weak(b, p):
    return {"box": b, "p": p}


DOG = [0.3408, 0.2223, 0.4247, 0.3525]
DOG_WEAK = [weak([0.3461, 0.2300, 0.4251, 0.3521], 0.775), weak([0.3524, 0.2529, 0.4251, 0.3546], 0.618)]
JEANS = [0.5008, 0.2772, 0.7219, 0.671]
JEANS_WEAK = [weak([0.5079, 0.2754, 0.725, 0.6749], 0.591)]
ELSEWHERE = [weak([0.80, 0.10, 0.90, 0.20], 0.775)]
LOW = [weak([0.3461, 0.2300, 0.4251, 0.3521], 0.30)]

CASES = {   # per frame: (verified box or None, weak boxes the watcher handed over)
    "dog, 1 of 4 verified": [(None, DOG_WEAK), (vbox(DOG, 0.948), []), (None, []), (None, [])],
    "jeans": [(None, JEANS_WEAK), (vbox(JEANS, 0.851), []), (None, []), (None, [])],
    "stray frame": [(None, []), (vbox(DOG, 0.948), []), (None, []), (None, [])],
    "weak elsewhere": [(None, ELSEWHERE), (vbox(DOG, 0.948), []), (None, []), (None, [])],
    "support under floor": [(None, LOW), (vbox(DOG, 0.948), []), (None, []), (None, [])],
    "weak only": [(None, DOG_WEAK)] * 4,
    "two verified": [(vbox(DOG, 0.95), []), (vbox(DOG, 0.96), DOG_WEAK)],
}


def run(seq, mode):
    cam = Cam()
    tr = T.Tracker(cam, None, clock=lambda: cam.t, log=lambda m: None, sleep=cam.sleep)
    tr.searching, tr.search_t0, tr.search_hits, tr.weak_shadow = True, 0.0, [], []
    tr.weak_agree = mode
    it = iter(seq)
    calls = [0]

    def find_pet(after):
        calls[0] += 1
        cam.sleep(0.2)
        v, w = next(it, (None, []))
        if mode == "shadow":                   # watch.verified_box hands weak boxes over only in shadow mode
            tr.last_weak = w
        return v
    tr.find_pet = find_pet
    got = tr.look()
    return got, tr.weak_shadow, calls[0], cam.moves


rows = {}
for name, seq in CASES.items():
    live_off, rows_off, calls_off, moves_off = run(seq, "off")
    live, r, calls, moves = run(seq, "shadow")
    # The live decision, the frames judged and the motor are the same with the shadow on or off.
    assert (live is None) == (live_off is None) and (live is None or list(live) == list(live_off)), (name, live, live_off)
    assert calls == calls_off and moves == moves_off == 0, (name, calls, calls_off, moves)
    assert rows_off == [], (name, rows_off)
    rows[name] = (live, r)

live, r = rows["dog, 1 of 4 verified"]
assert live is None, "the shadow must not confirm: the live rule needs 2 agreeing verified frames"
assert len(r) == 1, f"no weak_agree_shadow row for a look with a verified frame: {r}"
row = r[0]
assert row["would_confirm"] is True and row["flip"] is True and row["live"] == "not confirmed", row
assert row["support"]["p"] == 0.775 and row["support"]["frame"] == 0 and row["support"]["verified_frame"] == 1, row
assert 0.8 < row["support"]["iou"] < 0.95, row["support"]
assert [f["p"] for f in row["frames"]] == [None, 0.948, None, None] and row["frames"][0]["weak"] == [0.775, 0.618], row
assert row["search"] == 0.0 and row["floor"] == T.WEAK_AGREE_FLOOR, row
json.dumps(row)                                              # it is written to search.json and the journal

live, r = rows["jeans"]
assert live is None and r[0]["flip"] is True and r[0]["support"]["p"] == 0.591, r   # the decoy the shadow must measure
for name in ("stray frame", "weak elsewhere"):
    live, r = rows[name]
    assert live is None and len(r) == 1 and r[0]["support"] is None and r[0]["would_confirm"] is False, (name, r)
live, r = rows["support under floor"]
assert live is None and r[0]["support"]["p"] == 0.30 and r[0]["would_confirm"] is False, r
assert rows["weak only"] == (None, []), "weak boxes alone never make a row or a find"
live, r = rows["two verified"]
assert live is not None and r[0]["live"] == "confirmed" and r[0]["flip"] is False, r

# At most WEAK_AGREE_ROWS rows per search, however many looks it makes.
cam = Cam()
tr = T.Tracker(cam, None, clock=lambda: cam.t, log=lambda m: None, sleep=cam.sleep)
tr.searching, tr.search_t0, tr.search_hits, tr.weak_shadow, tr.weak_agree = True, 0.0, [], [], "shadow"
for _ in range(T.WEAK_AGREE_ROWS + 5):
    seq = iter(CASES["dog, 1 of 4 verified"])
    tr.find_pet = lambda after, seq=seq: (lambda v_w: (setattr(tr, "last_weak", v_w[1]), v_w[0])[1])(next(seq, (None, [])))
    assert tr.look() is None
assert len(tr.weak_shadow) == T.WEAK_AGREE_ROWS == 40, len(tr.weak_shadow)

# Outside a search (no searching flag) nothing is logged.
cam = Cam()
tr = T.Tracker(cam, None, clock=lambda: cam.t, log=lambda m: None, sleep=cam.sleep)
seq = iter(CASES["dog, 1 of 4 verified"])
tr.find_pet = lambda after: (lambda v_w: (setattr(tr, "last_weak", v_w[1]), v_w[0])[1])(next(seq, (None, [])))
tr.look()
assert not getattr(tr, "weak_shadow", None)

# The watcher hands the look the sub-cut-off boxes it already scored: no extra detector or verifier call.
watch.log = lambda *a: None


class Det:
    def __init__(self):
        self.calls = 0

    def detect(self, img, min_score=0.1, shape=None, **k):
        self.calls += 1
        return [{"label": "dog", "score": 0.6, "box": [0.1, 0.1, 0.3, 0.3]},
                {"label": "dog", "score": 0.5, "box": [0.5, 0.5, 0.7, 0.7]},
                {"label": "cat", "score": 0.4, "box": [0.4, 0.1, 0.5, 0.2]}]


class Ver:
    threshold = 0.8

    def __init__(self):
        self.calls = 0

    def prob(self, img, box):
        self.calls += 1
        return {0.1: 0.9, 0.5: 0.62, 0.4: 0.05}[box[0]]     # one accepted, one weak, one toy-like (under WEAK_MIN)


def verified(mode):
    w = watch.Watch.__new__(watch.Watch)
    w.privacy_on = lambda: False
    w.governor_ok = lambda: True
    w.det, w.det_dynamic, w.verifier = Det(), False, Ver()
    w.tracker = T.Tracker(Cam(), None, clock=lambda: 0.0, log=lambda m: None)
    w.tracker.searching, w.tracker.search_t0 = True, 0.0
    w.tiled_box = lambda *a, **k: None
    w.record_search_frame = lambda *a, **k: None
    w.setting = lambda key, default=None: mode if key == "weak_agree" else default
    box = w.verified_box(object(), settled=True, look=1.0)
    return box, w.tracker, w.det.calls, w.verifier.calls


box, tr, dc, vc = verified(None)                              # no setting: shadow is the default
assert box is not None and box.p == 0.9 and tr.weak_agree == "shadow", (box, getattr(tr, "weak_agree", None))
assert tr.last_weak == [{"box": [0.5, 0.5, 0.7, 0.7], "p": 0.62}], tr.last_weak
box2, tr2, dc2, vc2 = verified("off")
assert list(box2) == list(box) and tr2.weak_agree == "off" and tr2.last_weak is None, (tr2.weak_agree, tr2.last_weak)
assert (dc, vc) == (dc2, vc2) == (1, 3), (dc, vc, dc2, vc2)     # same model calls with the shadow on or off
assert verified("on")[1].weak_agree == "shadow", "there is no deciding mode yet"

# The rows go into search.json with the search and one journal line each, never an event; cleared for the next one.
watch.SEARCHES = tempfile.mkdtemp()
watch.now = lambda: 1_797_000_000.0
journal = []
watch.log = lambda *a: journal.append(a)
events = []
watch.add_event = lambda con, kind, data: events.append(kind)
w = watch.Watch.__new__(watch.Watch)
w.tracker = T.Tracker(Cam(), None, clock=lambda: 0.0, log=lambda m: None)
w.tracker.weak_shadow = [rows["dog, 1 of 4 verified"][1][0]]
w.search_rec = {"t0": 1_797_000_000.0, "frames": [], "stop_move": None}
w.save_search_evidence("search (out of sight 60 s): not found on 3 rows", asked=False, con=object())
(sd,) = [dp for dp, _, fs in os.walk(watch.SEARCHES) if "search.json" in fs]
meta = json.load(open(os.path.join(sd, "search.json")))
assert len(meta["weak_agree_shadow"]) == 1 and meta["weak_agree_shadow"][0]["flip"] is True, meta.get("weak_agree_shadow")
lines = [a for a in journal if a and a[0] == "weak_agree_shadow"]
assert len(lines) == 1 and json.loads(lines[0][1])["flip"] is True, journal
assert "weak_agree_shadow" not in events, events               # every event is a card in the owners' feed
assert w.tracker.weak_shadow == []
print("weak agree shadow: rows logged next to an unchanged live decision; same frames, model calls and moves; default shadow")
