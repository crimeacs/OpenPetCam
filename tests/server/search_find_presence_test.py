"""A search's confirmed find counts as a sighting (report 20261110-092938).

She lay asleep in plain view. After a centring move the routine detector stopped accepting her; every ~47 s a search
"found her where the camera already was in 1-2 s", but only the tracker heard it, so the app said "out of sight, seen
74 s ago". Here: the find updates presence and seeds the still hold (capped at SEARCH_HOLD_MAX), and the bounds hold:
a stale or already-used find, a recentred view, a changed patch, privacy and the flag off.
  python3 tests/server/search_find_presence_test.py
"""
import os
import shutil
import sys
import tempfile
import types

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
import watch  # noqa: E402

watch.log = lambda *a: None
tmp = tempfile.mkdtemp()
watch.SETTINGS = os.path.join(tmp, "settings.json")
watch.add_event = lambda *a, **k: None

rng = np.random.default_rng(3)
room = rng.integers(40, 200, size=(360, 640), dtype=np.uint8)
dog = room.copy()
dog[110:155, 220:440] = 210 + rng.integers(0, 25, size=(45, 220), dtype=np.uint8)
dog[155:200, 220:440] = 140 + rng.integers(0, 25, size=(45, 220), dtype=np.uint8)
box = [220 / 640, 110 / 360, 440 / 640, 200 / 360]


def img(a, noise=2):
    return Image.fromarray(np.clip(a.astype(int) + rng.integers(-noise, noise + 1, a.shape), 0, 255).astype(np.uint8))


clock = [0.0]
watch.now = lambda: clock[0]
picture = [img(dog)]


def make():
    w = watch.Watch.__new__(watch.Watch)
    w.pose = (790, 379)
    w.camera_moved_near = lambda t, before=2.0, after=0: False
    w.present, w.last_seen, w.gone_since = True, 0.0, None
    w.present_since, w.rest_since, w.moving_since = 0.0, 0.0, None
    w.clips = types.SimpleNamespace(want=lambda *a: None)
    w.save_thumb = lambda *a: None
    w.privacy_on = lambda: False
    w.frames = types.SimpleNamespace(latest=lambda: picture[0])
    w.tracker = types.SimpleNamespace(found=None)
    w.still_ref = None
    return w


def cycle(w, t, detected=False):
    """One watcher cycle's presence part, as Watch.cycle does it."""
    clock[0] = t
    seen = {"box": box} if detected else None
    score = watch.PRESENT_SCORE if detected else 0.0
    held = w.still_hold(t, picture[0], seen, False)
    if held is not None and score < watch.PRESENT_SCORE:
        w.update_pet(None, t, watch.PRESENT_SCORE, False, b"", held)
    else:
        w.update_pet(None, t, score, False, b"", box if detected else None)


def search_found(w, t, view_changed=False):
    """The tracker's search returned 'found her ...' at t; the watcher hands the find to presence."""
    clock[0] = t
    w.tracker.found = {"t": t, "box": list(box), "view_changed": view_changed}
    return w.note_search_find(None, b"")


def out_of_sight(w, t):
    """What the app reads: present but not seen for UNSEEN_AFTER, or not present at all."""
    return not w.present or t - w.last_seen > watch.UNSEEN_AFTER


def replay(w):
    """The report: last routine sighting at 0 s, then (after a camera move, so no hold) misses every 3 s, and a search
    that finds her where the camera already was every ~47 s. Returns the times the app would say 'out of sight'."""
    w.still_ref = None                               # the centring move ended any hold
    bad = []
    next_find = 47.0
    for t in range(3, 300, 3):
        if t >= next_find:
            assert search_found(w, next_find) in (True, False)
            next_find += 47.0
        cycle(w, float(t))
        if out_of_sight(w, float(t)):
            bad.append(t)
    return bad


# 1) The report's sequence. Without the hand-over the app says "out of sight" for most of it; with it, never after the
#    first find (47 s, before which 30 s of misses are the existing UNSEEN_AFTER rule).
watch.SEARCH_FIND_PRESENCE = False
w = make()
cycle(w, 0.0, detected=True)
bad_off = replay(w)
assert bad_off and max(bad_off) > 200, bad_off
watch.SEARCH_FIND_PRESENCE = True
picture[0] = img(dog)
w = make()
cycle(w, 0.0, detected=True)
bad_on = replay(w)
assert all(t < 47 for t in bad_on), bad_on
assert w.held_since is not None and w.held_since >= 47, w.held_since
print(f"report replay: out of sight at {len(bad_off)} cycles before, {len(bad_on)} after (all before the first find)")

# 2) One find alone keeps her present while her patch is unchanged, until SEARCH_HOLD_MAX, not STILL_HOLD_MAX.
w = make()
assert search_found(w, 100.0)
for t in range(103, int(100 + watch.SEARCH_HOLD_MAX), 30):
    cycle(w, float(t))
    assert not out_of_sight(w, float(t)), t
cycle(w, 100.0 + watch.SEARCH_HOLD_MAX + 5)
assert w.still_ref is None, "a search-seeded hold outlived SEARCH_HOLD_MAX"
assert watch.SEARCH_HOLD_MAX < watch.STILL_HOLD_MAX
print("search-seeded hold: capped at", watch.SEARCH_HOLD_MAX, "s")

# 3) She got up: the patch changes and the hold ends at once.
w = make()
search_found(w, 100.0)
picture[0] = img(room)
cycle(w, 103.0)
assert w.still_ref is None and w.held_since is None
picture[0] = img(dog)
print("patch change ends it")

# 4) Bounds on the find itself: used once, ignored when stale, no hold from a box taken before a recentring move,
#    nothing during privacy, no hold with the flag off.
w = make()
assert search_found(w, 100.0)
assert not w.note_search_find(None, b""), "the same find was used twice"
w = make()
w.tracker.found = {"t": 100.0, "box": list(box), "view_changed": False}
clock[0] = 100.0 + watch.SEARCH_FIND_FRESH + 1
assert not w.note_search_find(None, b"") and w.last_seen == 0.0, "a stale find was used"
w = make()
assert search_found(w, 100.0, view_changed=True)
assert w.last_seen == 100.0 and w.still_ref is None, "a pre-move box seeded the hold"
w = make()
w.privacy_on = lambda: True
assert not search_found(w, 100.0) and w.last_seen == 0.0
with open(watch.SETTINGS, "w") as f:
    f.write('{"still_hold": false}')
w = make()
assert search_found(w, 100.0) and w.last_seen == 100.0 and w.still_ref is None
os.remove(watch.SETTINGS)
print("bounds: once, fresh only, not after a recentre, not in privacy, flag off")

# 5) The tracker side: a search that finds her where the camera already was records the box, view unchanged.
from tracker_test import World, tracker_for  # noqa: E402
wd = World(X=1850, pet=1850)
tr = tracker_for(wd)
res = tr.search("test")
assert "where the camera already was" in res, res
assert tr.found and not tr.found["view_changed"] and len(tr.found["box"]) == 4, tr.found
wd = World(X=1850, pet=99999)
tr = tracker_for(wd)
res = tr.search("test")
assert "not found" in res and tr.found is None, (res, tr.found)
print("tracker records the confirmed box")

shutil.rmtree(tmp, ignore_errors=True)
print("search find presence ok")
