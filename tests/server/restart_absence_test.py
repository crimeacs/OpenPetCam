"""A watcher restart must not reset how long she has been out of view.

Regression for report 20261130-162836: she was last seen 33 min before the report, a deploy restarted the
watcher 8 min before it, and the app said "not in view for at least 8m". Start-up now restores her last
sighting from obs when she had already left. Runs locally:
  python3 tests/server/restart_absence_test.py
"""
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
sys.path.insert(0, "/opt/petcam")
import watch  # noqa: E402

watch.log = lambda *a: None


def fresh(rows):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE obs(ts REAL, score REAL, person REAL, box TEXT, motion REAL, present INT, moving INT)")
    con.executemany("INSERT INTO obs VALUES(?,?,0,NULL,0,?,0)", rows)
    w = watch.Watch.__new__(watch.Watch)
    w.present, w.last_seen, w.gone_since = False, 0.0, None
    return w, con


T = 1_000_000.0
restart = T + 25 * 60
# Seen until T, the 3-min leave debounce keeps present=1 with no detection, then 22 min of empty floor.
rows = [(T - 60 + i * 3, 0.9, 1) for i in range(21)]
rows += [(T + 3 + i * 3, 0.0, 1) for i in range(59)]
rows += [(T + 180 + i * 3, 0.0, 0) for i in range(400)]
w, con = fresh(rows)
w.gone_since = restart                       # what __init__ sets
w.restore_absence(con, restart)
assert w.gone_since == T and w.last_seen == T, f"gone_since must be her last sighting, got {w.gone_since - T:+.0f} s"

# Present at shutdown: nothing restored (she may still be there; an old gone_since would fire "appeared").
w, con = fresh([(T, 0.9, 1), (T + 3, 0.0, 1)])
w.gone_since = restart
w.restore_absence(con, restart)
assert w.gone_since == restart and w.last_seen == 0.0, "present at shutdown must keep the start-up clock"

# A sighting older than RESTORE_GONE_MAX is not restored; neither is an empty table.
old = restart - watch.RESTORE_GONE_MAX - 60
w, con = fresh([(old, 0.9, 1), (old + 300, 0.0, 0)])
w.gone_since = restart
w.restore_absence(con, restart)
assert w.gone_since == restart, "a sighting past the cap must not be restored"
w, con = fresh([])
w.gone_since = restart
w.restore_absence(con, restart)
assert w.gone_since == restart

# A broken database keeps the old behaviour instead of crashing start-up.
w, _ = fresh([])
w.gone_since = restart
bad = sqlite3.connect(":memory:")
assert w.restore_absence(bad, restart) is None and w.gone_since == restart
print("restart absence ok")
