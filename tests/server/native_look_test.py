"""The routine check's second look at the frame's native size (server/watch.py Watch.native_look, NATIVE_ROUTINE).

She lies in plain view and the usual 256x416 pass proposes nothing (or calls her a person); the native-size pass sees
her. It runs only on a miss beside a sighting the usual pass verified at most NATIVE_RECENT s ago, with the camera
unmoved, and its box must overlap that sighting and pass the verifier. An empty room, a lookalike elsewhere in the
picture, an old sighting, a moved camera or the settings flag off: no extra sighting.
  python3 tests/server/native_look_test.py
"""
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
os.environ.setdefault("PETCAM_SITE_ENV", os.path.join(HERE, "..", "..", "config", "site.env.example"))
import watch  # noqa: E402

watch.log = lambda *a: None
tmp = tempfile.mkdtemp()
watch.SETTINGS = os.path.join(tmp, "settings.json")

HER = [0.48, 0.40, 0.64, 0.55]                 # where the usual pass verified her
HER_NATIVE = [0.477, 0.411, 0.619, 0.548]      # the native pass's box on the same dog (report 20261105-143142)
TOY = [0.25, 0.80, 0.34, 0.95]                 # a plush toy elsewhere in the picture


class Det:
    def __init__(self, native):
        self.native, self.calls = native, []

    def detect(self, img, min_score=0.1, shape=None):
        self.calls.append(shape)
        return [dict(f) for f in self.native] if shape == watch.NATIVE_SHAPE else []


class Ver:
    threshold = 0.8142

    def __init__(self, p):
        self.p = p

    def prob(self, img, box):
        return self.p


def make(native=None, p=0.95):
    w = watch.Watch.__new__(watch.Watch)
    w.det = Det([{"label": "cat", "score": 0.11, "box": HER_NATIVE}] if native is None else native)
    w.det_dynamic, w.verifier = True, Ver(p)
    w.tracker = types.SimpleNamespace(last_move=-1e9)
    w.pose = (1200, 500)
    w.camera_moved_near = lambda t, before=2.0, after=0: False
    w.last_found = []
    return w


def seen(w, t):
    """A cycle whose usual pass verified her."""
    w.last_found = [{"label": "dog", "score": 0.6, "box": HER, "verified": 0.97}]
    w.native_look(None, t)
    assert w.det.calls == [], "a verified sighting needs no second look"


def missed(w, t, found=None):
    """A cycle whose usual pass accepted nothing; returns the native boxes that now count as her."""
    w.last_found = found or []
    w.native_look(None, t)
    return [f for f in w.last_found if f.get("native")]


# 1) Verified, then missed in the same place: the native look finds her, and she passes as a verified proposal.
w = make()
seen(w, 0.0)
got = missed(w, 10.0)
assert len(got) == 1 and got[0]["box"] == HER_NATIVE and got[0]["verified"] >= w.verifier.threshold, got
assert w.det.calls == [watch.NATIVE_SHAPE], w.det.calls
print("missed beside a fresh sighting: the native look finds her")

# 2) The usual pass called her a person (report 20261105-205458): still a miss, still looked at again.
w = make([{"label": "dog", "score": 0.48, "box": HER_NATIVE}])
seen(w, 0.0)
assert len(missed(w, 10.0, [{"label": "person", "score": 0.36, "box": HER}])) == 1
print("person label on her: the native look finds her")

# 3) No sighting before (an empty room all day): no extra pass at all, so no extra chance of a false sighting.
w = make()
assert missed(w, 10.0) == [] and w.det.calls == [], w.det.calls
print("no fresh sighting: no native look")

# 4) The sighting is older than NATIVE_RECENT: no extra pass.
w = make()
seen(w, 0.0)
assert missed(w, watch.NATIVE_RECENT + 1) == [] and w.det.calls == []
print("old sighting: no native look")

# 5) A lookalike the verifier accepts, away from where she was (the plush toy): not her.
w = make([{"label": "bear", "score": 0.13, "box": TOY}])
seen(w, 0.0)
assert missed(w, 10.0) == [] and w.det.calls == [watch.NATIVE_SHAPE]
print("accepted box elsewhere in the picture: ignored")

# 6) The verifier still decides.
w = make(p=0.5)
seen(w, 0.0)
assert missed(w, 10.0) == []
print("verifier rejects: ignored")

# 7) People are never the pet.
w = make([{"label": "person", "score": 0.7, "box": HER_NATIVE}])
seen(w, 0.0)
assert missed(w, 10.0) == []
print("native person box: ignored")

# 8) The camera moved since the sighting (pose, the tracker's own move, or a person's move): the old box means nothing.
for change in ("pose", "tracker", "person"):
    w = make()
    seen(w, 0.0)
    if change == "pose":
        w.pose = (1500, 500)
    elif change == "tracker":
        w.tracker.last_move = 5.0
    else:
        w.camera_moved_near = lambda t, before=2.0, after=0: True
    assert missed(w, 10.0) == [] and w.det.calls == [], change
    w.pose, w.tracker.last_move, w.camera_moved_near = (1200, 500), -1e9, lambda t, before=2.0, after=0: False
    assert missed(w, 20.0) == [] and w.det.calls == [], "the anchor came back after a move"
print("camera moved: no native look, and the anchor is gone")

# 9) Native sightings cannot keep themselves going: only the usual pass sets the anchor.
w = make()
seen(w, 0.0)
assert len(missed(w, 10.0)) == 1
assert len(missed(w, 100.0)) == 1
assert missed(w, watch.NATIVE_RECENT + 5) == [], "a native sighting extended its own anchor"
print("native sightings do not refresh the anchor")

# 10) At most one extra pass per NATIVE_ROUTINE_EVERY s, however often the usual pass runs.
w = make()
seen(w, 0.0)
for t in (10.0, 11.0, 12.0, 13.0, 10.0 + watch.NATIVE_ROUTINE_EVERY):
    missed(w, t)
assert w.det.calls == [watch.NATIVE_SHAPE] * 2, w.det.calls
print("rate limit holds")

# 11) settings.json "native_look": false turns it off; without the free-shape model there is nothing to run.
with open(watch.SETTINGS, "w") as f:
    json.dump({"native_look": False}, f)
w = make()
seen(w, 0.0)
assert missed(w, 10.0) == [] and w.det.calls == []
os.remove(watch.SETTINGS)
w = make()
w.det_dynamic = False
seen(w, 0.0)
assert missed(w, 10.0) == [] and w.det.calls == []
print("settings flag off, or no free-shape model: no native look")

# 12) The app knows the setting.
import app  # noqa: E402
assert app.SETTING_KEYS.get("native_look") is bool and app.SETTING_DEFAULTS.get("native_look") is True
shutil.rmtree(tmp, ignore_errors=True)
print("native look ok")
