#!/usr/bin/env python3
"""Fixed offline CPU experiment for the camera watcher. See program.md for the protocol."""
import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve()
SCREEN_PAIRS = 12
CONFIRM_SECONDS = 300
BATCH = 48


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def revision(name):
    return git("rev-parse", "--verify", "--end-of-options", name + "^{commit}").decode().strip()


def source_tree(ref, directory):
    directory.mkdir()
    # Materialize only committed Python source. No credentials, model files or live checkout imports.
    paths = git("ls-tree", "--name-only", ref + ":server").decode().splitlines()
    for name in paths:
        if name.endswith(".py"):
            (directory / name).write_bytes(git("show", ref + ":server/" + name))


def cases(folder, holdout):
    # Split by capture session rather than putting adjacent frames on both sides.
    groups = sorted({p.parent for p in folder.rglob("*.jpg")})
    if len(groups) < 5:
        raise ValueError("provide JPEGs from at least five search sessions")
    selected = [p for i, p in enumerate(groups) if (i % 4 == 0) == holdout]
    data = [p.read_bytes() for group in selected for p in sorted(group.glob("*.jpg"))]
    if len(data) < 12 or any(not b for b in data):
        raise ValueError("insufficient or empty frames")
    return data


class EndReplay(Exception):
    pass


class Feed(io.BytesIO):
    def readline(self, *args):
        line = super().readline(*args)
        if not line:
            raise EndReplay
        return line


def worker(tree, folder, holdout):
    import numpy as np
    from PIL import Image
    tree = tree.resolve()
    sys.path.insert(0, str(tree))
    import watch
    if Path(watch.__file__).resolve().parent != tree or Path(sys.modules["detector"].__file__).resolve().parent != tree:
        raise RuntimeError("foreign module in benchmark")
    images = cases(folder, holdout)
    frames = [Image.open(io.BytesIO(blob)).convert("RGB") for blob in images]
    if any(im.size != (640, 360) for im in frames):
        raise ValueError("expected 640x360 camera JPEGs")
    packets = [b"J %d\n" % len(b) + b for b in images]
    # The sink enforces the real tensor boundary including a potential contiguous copy by ONNX Runtime.
    class Sink:
        def run(self, _, feed):
            self.tensor = np.ascontiguousarray(feed["input"])
            return [np.zeros(1, dtype=np.float32)]

    verifier = watch.Verifier.__new__(watch.Verifier)
    verifier.cfg, verifier.sess, verifier.inp = {"mode": "finetuned"}, Sink(), "input"
    watch.privacy_flag = lambda: False
    watch.camera_moved_at_recently = lambda: False
    watch.now = lambda: 1000.

    def reject_log(*args):
        raise RuntimeError("unexpected watcher log in replay")

    watch.log = reject_log
    clock = time.process_time_ns

    def replay(mode, ids, check):
        h = hashlib.sha256()
        fs = watch.FrameSource()
        fs.desired_mode = lambda: mode
        fs.push_fps = lambda mode: 2 if mode == "idle" else 5
        fs.push_cmd = lambda fps: []
        source = SimpleNamespace(stdout=Feed(b"".join(packets[i] for i in ids)), kill=lambda: None, wait=lambda: None)
        count = 0

        def receive(_, motion):
            nonlocal count
            count += 1
            image = fs.latest() if check or count % (6 if mode == "idle" else 5) == 0 else None
            if check:
                if image is None or image.mode != "RGB" or image.size != (640, 360):
                    raise ValueError("missing frame")
                h.update(image.tobytes())
                h.update(fs.got_jpeg)
                h.update(fs.prev_small.tobytes())
                h.update(json.dumps([motion, fs.motion_c, fs.wake.is_set()], allow_nan=False).encode())
                if fs.motion_track.buf:
                    h.update(fs.motion_track.buf[-1][1].tobytes())
                fs.wake.clear()

        fs.on_frame = receive
        # Replace the producer and watchdog only. Exercise the real frame loop and consumer.
        with patch.object(watch.subprocess, "Popen", lambda *a, **kw: source), \
                patch.object(watch.threading.Thread, "start", lambda self: None):
            start = clock()
            try:
                fs.run()
            except EndReplay:
                pass
            cost = clock() - start
        if count != len(ids):
            raise RuntimeError("lost frames")
        return cost, h.hexdigest()

    def verify(ids, check):
        h = hashlib.sha256()
        start = clock()
        for i in ids:
            width = (12 + (i * 73) % 300) / 640
            box = [.12, .11, .12 + width, .11 + 1.5 * width]
            verifier.prob(frames[i], box)
            if check:
                x = verifier.sess.tensor
                if x.shape != (1, 3, 224, 224) or x.dtype != np.float32 or not np.isfinite(x).all():
                    raise ValueError("bad model input")
                h.update(x.tobytes())
        return clock() - start, h.hexdigest()

    # Reject on any difference, even if a single bit flips outside the timed subset.
    whole = list(range(len(images)))
    proof = [digest(b"".join(packets)), replay("idle", whole, True)[1],
             replay("push", whole, True)[1], verify(whole, True)[1]]
    print(json.dumps({"proof": proof, "count": len(images)}), flush=True)
    for line in sys.stdin:
        ids = [(int(line) * BATCH + i) % len(images) for i in range(BATCH)]
        costs = [replay("idle", ids, False)[0], replay("push", ids, False)[0], verify(ids[::3], False)[0]]
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576 if sys.platform == "darwin" else 1024)
        print(json.dumps([*[v / 1e6 for v in costs], rss], allow_nan=False), flush=True)


def measure(args):
    base, candidate = revision(args.base), revision(args.candidate)
    if set(git("diff", "--name-only", base, candidate, "--", "server").decode().splitlines()) - {"server/watch.py"}:
        raise ValueError("only watcher changes are eligible")
    workers = []
    with tempfile.TemporaryDirectory() as directory:
        try:
            for i, ref in enumerate((base, candidate)):
                tree = Path(directory) / str(i)
                source_tree(ref, tree)
                env = dict(os.environ, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", PETCAM_SITE_ENV=os.devnull,
                           PETCAM_PET_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1")
                workers.append(subprocess.Popen([sys.executable, str(SCRIPT), "--worker", str(tree),
                                                 "--frames", str(args.frames.resolve())] + (["--confirm"] if args.confirm else []),
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=tree, env=env))
            receipts = [json.loads(p.stdout.readline()) for p in workers]
            if receipts[0] != receipts[1]:
                raise ValueError("output parity failure")

            def run(index, n):
                p = workers[index]
                p.stdin.write(str(n) + "\n")
                p.stdin.flush()
                record = json.loads(p.stdout.readline())
                if len(record) != 4 or not all(math.isfinite(v) and v > 0 for v in record):
                    raise ValueError("invalid timing or memory sample")
                return record

            for i in (0, 1):
                run(i, 0)
            start = time.monotonic()
            pairs = []
            while len(pairs) < SCREEN_PAIRS or (args.confirm and time.monotonic() - start < CONFIRM_SECONDS):
                n = len(pairs)
                order = (0, 1) if n % 2 == 0 else (1, 0)
                results = {i: run(i, n) for i in order}
                pairs.append([results[0], results[1]])
            elapsed = time.monotonic() - start
        finally:
            for p in workers:
                p.stdin.close()
                if p.poll() is None:
                    p.terminate()
                p.wait(timeout=5)
                p.stdout.close()
    def score(x):
        return sum(x[:3])
    ratios = [score(b) / score(a) for a, b in pairs]
    by_stage = [statistics.median(b[k] / a[k] for a, b in pairs) for k in range(3)]
    med = statistics.median(ratios)
    wins = sum(x < 1 for x in ratios)
    peak = [max(pair[i][3] for pair in pairs) for i in (0, 1)]
    keep = med <= .97 and wins >= .80 * len(pairs) and max(by_stage) <= 1.05 and peak[1] <= peak[0] + 12
    result = dict(protocol=digest(SCRIPT.read_bytes()), base=base, candidate=candidate, holdout=args.confirm,
                  data=receipts[0], seconds=elapsed, n=len(pairs), wins=wins, rss_mib=peak, ratio=med,
                  stages=dict(zip(("idle", "push", "verification"), by_stage)),
                  median_ms=[statistics.median(score(p[i]) for p in pairs) for i in (0, 1)],
                  status="baseline" if base == candidate else ("keep" if keep else "discard"))
    with args.output.open("x") as f:
        json.dump(dict(result, pairs=pairs), f, allow_nan=False)
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=Path, default=ROOT / "eval/searches")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--base", default="v0.5.1")
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args.worker, args.frames, args.confirm)
    elif args.output:
        measure(args)
    else:
        parser.error("--output is required")
