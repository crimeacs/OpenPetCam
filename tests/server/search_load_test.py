"""Automatic searches stay off while the watcher's still hold knows where she is, and are capped per hour.

On 11-10 Follow started 111 automatic searches (up to 14 in an hour, about 10 CPU-s each) and the server's CPU credits ran
out; 41 of them "found her where the camera already was", often every ~48 s while she lay asleep and the still hold kept
her present. Here:
  1. a timer search does not start while the hold is active (`known`), and starts once the hold ends (she got up);
  2. the after-find re-search does not start either while the hold is active;
  3. the owner's Find still searches while held and with the hourly ceiling full;
  4. at most AUTO_SEARCH_MAX_HOUR automatic searches in an hour (0 turns the ceiling off);
  5. Watch.search_known: the hold counts only while its sighting is at most SEARCH_EVERY s old and the setting is on.
  python3 tests/server/search_load_test.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
import tracker as T  # noqa: E402
from tracker_test import World, tracker_for  # noqa: E402


def wait(tr, w, seconds, **kw):
    out = []
    for _ in range(int(seconds)):
        w.advance(1.0)
        a = tr.step(None, moving=False, **kw)
        if a and a.startswith("search"):
            out.append((round(w.t), a))
    return out


# 1. Held: no timer search however long the detector misses her; the hold ends -> a search starts at once.
w = World(X=1850, pet=1850)
tr = tracker_for(w)
s = wait(tr, w, T.SEARCH_EVERY + T.SEARCH_AFTER + 60, known=True)
assert not s, f"a timer search started while the still hold knew where she was: {s}"
assert tr.known_skips == 1, tr.known_skips
s = wait(tr, w, 3)
assert len(s) == 1, f"no search once the hold ended (a real departure must still be searched for): {s}"
print("held: no timer search;", "hold ended: searched:", s[0][1][:60])

# 2. After a find, the early re-search (SEARCH_AFTER) does not start while held.
w = World(X=1850, pet=1850)
tr = tracker_for(w)
assert "found her" in tr.search("test")
s = wait(tr, w, T.SEARCH_AFTER + 30, known=True)
assert not s, f"after-find search while held: {s}"
s = wait(tr, w, 3)
assert s, "after-find search did not start once the hold ended"
print("after find, held: no early search; hold ended: searched")

# 3. The owner's Find is never blocked: not by the hold, not by a full ceiling.
w = World(X=1850, pet=1850)
tr = tracker_for(w)
tr.auto_searches.extend([w.t] * T.AUTO_SEARCH_MAX_HOUR)
wait(tr, w, 5, known=True)
res = tr.search(reason="you asked")
assert "found her" in res, res
print("owner Find while held and capped:", res[:60])

# 4. Ceiling: dog sounds every few minutes for 2 h (each search 'not found') start at most AUTO_SEARCH_MAX_HOUR an hour.
assert T.AUTO_SEARCH_MAX_HOUR > 0
w = World(X=1850, pet=99999)
tr = tracker_for(w)
starts = []
t_end = w.t + 7200
while w.t < t_end:
    w.advance(1.0)
    a = tr.step(None, moving=False, sound=True)
    if a and a.startswith("search"):
        starts.append(w.t)
for t0 in starts:
    n = sum(1 for u in starts if t0 - 3600 < u <= t0)
    assert n <= T.AUTO_SEARCH_MAX_HOUR, (n, len(starts))
assert len(starts) >= T.AUTO_SEARCH_MAX_HOUR, len(starts)      # the ceiling bounds, it does not stop searching
old = T.AUTO_SEARCH_MAX_HOUR
T.AUTO_SEARCH_MAX_HOUR = 0
w = World(X=1850, pet=99999)
tr = tracker_for(w)
n_off = len(wait(tr, w, 7200, sound=True))
T.AUTO_SEARCH_MAX_HOUR = old
assert n_off > len(starts), (n_off, len(starts))
print(f"ceiling: {len(starts)} automatic searches in 2 h (max {T.AUTO_SEARCH_MAX_HOUR}/h); with 0: {n_off}")

# 5. Watch.search_known
import watch  # noqa: E402

watch.log = lambda *a: None
tmp = tempfile.mkdtemp()
watch.SETTINGS = os.path.join(tmp, "settings.json")
wa = watch.Watch.__new__(watch.Watch)
wa.held_since = None
assert not wa.search_known(1000.0)
wa.held_since = 1000.0 - 100
assert wa.search_known(1000.0)
wa.held_since = 1000.0 - T.SEARCH_EVERY - 1
assert not wa.search_known(1000.0), "a hold older than SEARCH_EVERY must let a search re-check her"
wa.held_since = 1000.0 - 100
with open(watch.SETTINGS, "w") as f:
    json.dump({"search_skip_known": False}, f)
assert not wa.search_known(1000.0), "settings search_skip_known: false must turn it off"
print("search_known: fresh hold yes, stale hold no, setting off no")
print("search load ok")
