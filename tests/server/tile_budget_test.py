"""Tile-pass budget during a search, through the real Tracker.look and Watch.find_pet / verified_box.

A throttled stop whose first tile pass is slow and finds nothing must not tile its later frames (each pass costs
~2 s per tile when the server is throttled). The view the search started in must still tile every frame: replay of
the search records lost 2 of 49 finds there without that exemption. A hit in the look turns tiling back on, a fast
empty pass changes nothing, and the next look starts over."""
import os
import sys
import threading
import types

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "server"))
sys.path.insert(0, HERE)
import watch  # noqa: E402
import tracker as T  # noqa: E402
from tracker_test import World  # noqa: E402

BOX = [0.4, 0.4, 0.6, 0.6]


class Frames:
    """A new frame every time one is taken."""
    def __init__(self, world):
        self.world, self.lock, self.frame, self.lag, self.n = world, threading.Lock(), object(), 0.0, 0

    @property
    def t(self):
        return self.world.t + 1 + self.n

    def latest(self):
        self.n += 1
        return Image.new("RGB", (64, 36))

    def want(self, *a):
        pass


def case(moved, tile_ms, tile_hits=(), whole_hits=(), frames=T.LOOK_FRAMES, looks=1):
    """`looks` looks at one stop. moved: the camera moved since the search started (not the start view). tile_ms:
    cost of each tile pass. tile_hits / whole_hits: frame numbers (0-based, counted across looks) whose tile pass /
    whole frame shows her."""
    world = World()
    world.t = 1000.0
    logs = []
    watch.now = lambda: world.t
    watch.log = lambda *a: logs.append(" ".join(map(str, a)))
    clock = [0.0]
    watch.tile_clock = lambda: clock[0]
    w = watch.Watch.__new__(watch.Watch)
    w.frames = Frames(world)
    w.privacy_on = lambda: False
    w.record_search_frame = lambda *a, **k: recorded.append(a[-1] if len(a) > 4 else None)
    recorded, tiled = [], []
    frame_no = lambda: w.frames.n - 1
    w.det = types.SimpleNamespace(detect=lambda img, **k: [{"label": "dog", "score": 0.5, "box": BOX}]
                                  if frame_no() in whole_hits else [])
    w.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.95)

    def tiled_box(img, thr, judged, **k):
        tiled.append(frame_no())
        clock[0] += tile_ms / 1000
        return (0.95, BOX) if frame_no() in tile_hits else None
    w.tiled_box = tiled_box
    tr = T.Tracker(world, w.find_pet, lambda: world.t, log=lambda m: None, sleep=world.sleep)
    w.tracker = tr
    tr.searching, tr.search_t0 = True, world.t - 30
    tr.last_move = world.t - 5 if moved else world.t - 100
    box = None
    for _ in range(looks):
        world.t += 1                       # a new settle boundary: a new look
        box = tr.look(frames=frames)
    return box, tiled, logs, recorded, tr


# 1. Throttled stop after a move: first pass slow (6 tiles x 2.2 s) and empty -> later frames whole-frame only.
box, tiled, logs, rec, _ = case(moved=True, tile_ms=13000)
assert box is None
assert tiled == [0], "a slow, empty first tile pass must stop tiling for the rest of the look, tiled frames %r" % tiled
assert sum("search: tile pass" in m for m in logs) == 1, logs
assert rec[0]["tile_ms"] == 13000 and rec[-1]["tile_look"][0] == 13000 and rec[-1]["tile_look"][1] >= 1, rec

# 2. The view the search started in: same slow empty first pass, she shows on the 2nd and 3rd tile passes -> found.
box, tiled, logs, _, _ = case(moved=False, tile_ms=13000, tile_hits=(1, 2))
assert box is not None, "the starting view must keep tiling every frame (replay: 2 finds lost without it)"
assert tiled == [0, 1, 2], tiled

# 3. A hit in the look (whole frame, frame 1) turns tiling back on for frame 2, which confirms her.
box, tiled, _, _, _ = case(moved=True, tile_ms=13000, whole_hits=(1,), tile_hits=(2,))
assert box is not None and tiled == [0, 2], (box, tiled)

# 4. Unthrottled: a fast empty first pass leaves every frame tiled, as before.
box, tiled, _, _, _ = case(moved=True, tile_ms=400)
assert tiled == [0, 1, 2], tiled

# 5. Each look starts over: after a slow empty look, the next look on the same watcher runs its first pass again
# (frame 3 is the second look's first frame) and logs it once more.
box, tiled, logs, _, _ = case(moved=True, tile_ms=13000, looks=2)
assert tiled == [0, 3], tiled
assert sum("search: tile pass" in m for m in logs) == 2, logs

# 6. Early exit in Watch.tiled_box when a confident hit (p >= max(thr, GLIMPSE_P)) is found: remaining tiles are skipped,
#    while a borderline hit below GLIMPSE_P still checks remaining tiles for a better box.
w6 = watch.Watch.__new__(watch.Watch)
calls6 = []
w6.tracker = types.SimpleNamespace(cam=types.SimpleNamespace(position=lambda: (0, 0)))
w6.det = types.SimpleNamespace(detect=lambda crop, **k: (calls6.append(1), [{"label": "dog", "score": 0.6, "box": BOX}])[1])
w6.is_decoy = lambda *a: False
tiles4 = [(0.0, 0.0, 0.5, 0.5), (0.5, 0.0, 1.0, 0.5), (0.0, 0.5, 0.5, 1.0), (0.5, 0.5, 1.0, 1.0)]
w6.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.95)
best6_low = w6.tiled_box(Image.new("RGB", (64, 36)), 0.8, [], tiles=tiles4, stop_p=max(0.8, T.GLIMPSE_P))
assert best6_low is not None and len(calls6) == 4, f"expected full scan below GLIMPSE_P, got {len(calls6)}"
calls6.clear()
w6.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.98)
best6 = w6.tiled_box(Image.new("RGB", (64, 36)), 0.8, [], tiles=tiles4, stop_p=max(0.8, T.GLIMPSE_P))
assert best6 is not None and len(calls6) == 1, f"expected early exit after 1 tile, got {len(calls6)}"

# 7. Wall-clock max_s stops scanning remaining tiles after >= max_s (always checks tile 0),
#    and search_tick() runs between tiles only during an active search (search_rec is not None).
clk7 = [100.0]
watch.now = lambda: clk7[0]
calls7, ticks7 = [], []
w7 = watch.Watch.__new__(watch.Watch)
w7.tracker = types.SimpleNamespace(cam=types.SimpleNamespace(position=lambda: (0, 0)))
w7.is_decoy = lambda *a: False
w7.verifier = types.SimpleNamespace(threshold=0.8, prob=lambda *a: 0.1)
w7.search_tick = lambda: ticks7.append(clk7[0])
w7.det = types.SimpleNamespace(detect=lambda crop, **k: (calls7.append(1), clk7.__setitem__(0, clk7[0] + 6.0), [])[2])
w7.search_rec = None
w7.tiled_box(Image.new("RGB", (64, 36)), 0.8, [], tiles=tiles4, max_s=10.0)
assert len(calls7) == 2 and ticks7 == [], f"expected 2 tiles within max_s=10 and no search_tick, got calls={len(calls7)} ticks={ticks7}"
calls7.clear()
clk7[0] = 200.0
w7.search_rec = {"frames": []}
w7.tiled_box(Image.new("RGB", (64, 36)), 0.8, [], tiles=tiles4, max_s=5.0)
assert len(calls7) == 1 and ticks7 == [206.0], f"expected tile 0 + 1 search_tick on immediate max_s=5 hit, got calls={len(calls7)} ticks={ticks7}"
print("tile budget: ok")
