#!/usr/bin/env python3
"""Repeatable bootstrap of the "is this really my pet?" verifier.

YOLOX (the first stage) finds dog-like things, including plush toys. This trains a
second stage that knows what your pet looks like, from crops labelled by Claude
(described by PET_DESCRIPTION / PET_LOOKALIKES in config/site.env):

  bootstrap_pet.py collect   pull snapshots (+ crops the watcher saved), run YOLOX loosely,
                               cut candidate crops, drop near-duplicates
  bootstrap_pet.py label     label NEW crops with `claude -p` via numbered contact sheets
                               (cached in labels.jsonl; re-runs only label what is new)
  bootstrap_pet.py train     MobileNetV2 features -> logistic regression; threshold chosen on the
                               dev days, reported on held-out test days, against the YOLOX-only baseline
  bootstrap_pet.py deploy    copy verifier.json (+ the feature model) to the server, restart watcher
  bootstrap_pet.py all       collect, label, train (deploy stays a separate, deliberate step)

Labels come from a different model family than the detector (Claude vs YOLOX/MobileNet), as the
evaluation rules require. Human answers from the app (events.label) override Claude's when present.
"""
import glob
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import time

import numpy as np
from PIL import Image, ImageDraw, UnidentifiedImageError

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
WORK = os.path.join(ROOT, "eval", "bootstrap")
MODELS = os.path.join(ROOT, "models")
from siteconf import HOST, KEY, PET, SITE, SSH  # noqa: E402

LABELS = ("pet", "toy", "other_animal", "person", "nothing")
SHEET_N = 40
# Optional: accept a crop the zero-shot "any dog breed" score is this sure about even if the trained model
# says no. OFF (None) since 2026-11-02 15:00: the black octopus toy scored 0.03-0.72 zero-shot as the
# afternoon sun moved across it, so a 0.5 backup let it through for over an hour (and kept "the dog" home
# while she was out on a walk). The trained model scored it 0.00 in every frame.
ZEROSHOT_BACKUP = None
PROMPT_VERSION = "v2"

sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, HERE)


def ssh(cmd):
    return subprocess.run(SSH + [cmd], check=True, capture_output=True, text=True).stdout


def load_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def append_jsonl(path, rows):
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


# ---------------------------------------------------------------- collect

COLLECT_LIMIT_S = float(os.environ.get("PETCAM_COLLECT_LIMIT", 3600))

def dhash(img, size=8):
    g = np.asarray(img.convert("L").resize((size + 1, size)), dtype=np.int16)
    bits = (g[:, 1:] > g[:, :-1]).flatten()
    return int("".join("1" if b else "0" for b in bits), 2)


def crop_box(im, box, margin=0.15):
    w, h = im.size
    x0, y0, x1, y1 = box
    mx, my = (x1 - x0) * margin, (y1 - y0) * margin
    return im.crop((int(max(0, (x0 - mx) * w)), int(max(0, (y0 - my) * h)),
                    int(min(w, (x1 + mx) * w)), int(min(h, (y1 + my) * h))))


def collect():
    from detector import Detector

    frames_dir = os.path.join(WORK, "frames")
    crops_dir = os.path.join(WORK, "crops")
    os.makedirs(frames_dir, exist_ok=True)
    os.makedirs(crops_dir, exist_ok=True)
    # 1) per-minute snapshots (kept 14 days on the server) and the candidate frames the watcher saved
    #    when it saw something dog-like. Only days not fully pulled yet: today and yesterday are always
    #    re-pulled (still growing), older days once. Streamed over ssh, never left in the server's /tmp.
    for remote, local in (("/var/lib/petcam/snaps", frames_dir), ("/var/lib/petcam/candidates", os.path.join(frames_dir, "cand"))):
        os.makedirs(local, exist_ok=True)
        days = sorted(d for d in ssh(f"sudo ls -1 {remote} 2>/dev/null || true").split() if len(d) == 10)
        have = set(os.listdir(local))
        want = [d for d in days if d not in have or d in days[-2:]]
        if want:
            # tar exits 1 when a file changes while read (today's folder gains a snapshot every minute): fine.
            r = subprocess.run(SSH + [f"sudo tar --warning=no-file-changed -C {remote} -cf - " + " ".join(want) + "; [ $? -le 1 ]"],
                               capture_output=True, timeout=1800)
            if r.returncode != 0:
                raise RuntimeError(f"pulling {remote} failed: {r.stderr[-300:]!r}")
            tar = r.stdout
            subprocess.run(["tar", "-xf", "-", "-C", local], input=tar, check=True, timeout=900)
    # 2) extra positive sources dropped by hand into eval/bootstrap/extra/<label>/*.jpg (optional)
    manifest_path = os.path.join(WORK, "manifest.jsonl")
    manifest = load_jsonl(manifest_path)
    seen_frames = {m["frame"] for m in manifest}
    # Frames already looked at, crop or not. Without this every night ran the detector over all ~36,000 kept frames
    # again (23 min), and the 12-21 run that was cut off lost everything it had done. Named after the detector, so a
    # new one looks at every frame once more.
    model = os.path.join(MODELS, "yolox_nano.onnx")
    with open(model, "rb") if os.path.exists(model) else io.BytesIO() as f:
        scanned_path = os.path.join(WORK, f"scanned-{hashlib.sha256(f.read()).hexdigest()[:12]}.txt")
    if os.path.exists(scanned_path):
        with open(scanned_path) as f:
            seen_frames.update(f.read().split("\n")[:-1])      # a line cut off by a kill is scanned again
    done, saved, started = [], 0, time.monotonic()

    def flush():
        nonlocal saved
        append_jsonl(manifest_path, new[saved:])               # crops first: a frame is "done" only once they are kept
        saved = len(new)
        with open(scanned_path, "a") as f:
            f.write("".join(f"{r}\n" for r in done))
        done.clear()
    hashes = [m["hash"] for m in manifest]
    det = Detector(model)
    new, skipped, late = [], 0, 0
    frames = sorted(glob.glob(f"{frames_dir}/*/*.jpg") + glob.glob(f"{frames_dir}/cand/*/*.jpg"))
    for p in frames:
        rel = os.path.relpath(p, frames_dir)
        if rel.startswith("cand/"):
            rel = rel[5:]                       # cand/<day>/<HHMMSS>.jpg -> <day>/<HHMMSS>.jpg
        if rel in seen_frames:
            continue
        if time.monotonic() - started > COLLECT_LIMIT_S:
            late += 1                           # the rest waits for tomorrow; labelling and the check-in still run
            continue
        if len(done) >= 200:
            flush()
        try:
            if os.path.getsize(p) == 0:
                skipped += 1
                continue
            im = Image.open(p).convert("RGB")
        except (OSError, UnidentifiedImageError):
            skipped += 1
            continue
        for f in det.detect(im, min_score=0.10):
            if f["label"] == "person":
                continue
            c = crop_box(im, f["box"])
            if c.width < 12 or c.height < 12:
                continue
            h = dhash(c)
            # near-duplicate: a still toy produces the same crop every minute for hours
            if any(bin(h ^ o).count("1") <= 5 for o in hashes[-400:]):
                continue
            hashes.append(h)
            cid = hashlib.sha1(f"{rel}{f['box']}".encode()).hexdigest()[:12]
            c.save(os.path.join(crops_dir, f"{cid}.jpg"), quality=92)
            new.append({"id": cid, "frame": rel, "day": rel[:10], "hour": rel[11:13], "box": f["box"],
                        "yolo_label": f["label"], "yolo_score": round(f["score"], 3), "hash": h})
        seen_frames.add(rel)
        done.append(rel)
    flush()
    extra = f" ({skipped} corrupt/empty skipped)" if skipped else ""
    extra += f" (time limit: {late} frames left for the next run)" if late else ""
    print(f"{len(frames)} frames scanned, {len(new)} new unique candidate crops, {len(manifest) + len(new)} total{extra}")


# ---------------------------------------------------------------- label (Claude)

PROMPT = """Read the image {sheet}. It is a grid of numbered crops (#{a} to #{b}) cut from a home pet camera
(day colour or night infrared black-and-white). The household's pet is {pet}.
Things in the home that can look like it: {lookalikes}.
For EACH number, choose exactly one label:
- pet: any visible part of {name} (even partial, blurry, lying down, infrared)
- toy: a toy or plush, not a living animal
- other_animal: a real animal that is not {name}
- person: a human
- nothing: furniture, floor, shadow, or nothing identifiable
Reply with ONLY a JSON object mapping each number (as a string) to its label, e.g. {{"{a}": "pet"}}."""


def make_sheet(crop_ids, path):
    cols, W, H = 8, 200, 150
    rows = (len(crop_ids) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * W, rows * (H + 18)), (20, 20, 20))
    dr = ImageDraw.Draw(sheet)
    for i, cid in enumerate(crop_ids):
        c = Image.open(os.path.join(WORK, "crops", f"{cid}.jpg")).convert("RGB")
        c.thumbnail((W - 4, H - 4))
        x, y = (i % cols) * W, (i // cols) * (H + 18)
        sheet.paste(c, (x + (W - c.width) // 2, y + 18))
        dr.text((x + 4, y + 3), f"#{i}", fill=(255, 214, 10))
    sheet.save(path, quality=88)


def claude_label(sheet_path, n):
    prompt = PROMPT.format(sheet=sheet_path, a=0, b=n - 1, name=PET, pet=SITE.get("PET_DESCRIPTION") or PET,
                           lookalikes=SITE.get("PET_LOOKALIKES") or "plush toys, balls, rope toys")
    env = dict(os.environ, CLAUDE_CODE_HOOKS_ENABLED="false")
    r = subprocess.run(["timeout", "-k", "5", "180", "claude", "-p", "--allowedTools", "Read", "--output-format", "json", prompt],
                       capture_output=True, text=True, env=env, cwd="/tmp")
    if r.returncode != 0:
        raise RuntimeError(f"claude -p failed ({r.returncode}): {r.stderr[-300:]}")
    out = json.loads(r.stdout)
    if out.get("is_error"):
        raise RuntimeError(f"claude -p error: {out.get('result', '')[:300]}")
    text = out["result"].strip()
    text = text[text.index("{"): text.rindex("}") + 1]
    labels = json.loads(text)
    return {int(k): v for k, v in labels.items() if v in LABELS}, out.get("total_cost_usd")


def label():
    manifest = load_jsonl(os.path.join(WORK, "manifest.jsonl"))
    labels_path = os.path.join(WORK, "labels.jsonl")
    done = {r["id"] for r in load_jsonl(labels_path) if r["source"] == "claude"}
    todo = [m["id"] for m in manifest if m["id"] not in done]
    cap = int(os.environ.get("PETCAM_LABEL_MAX", "0") or 0)
    if cap and len(todo) > cap:
        random.Random(len(todo)).shuffle(todo)          # a fair sample when there is a backlog
        todo = todo[:cap]
    print(f"{len(todo)} crops to label")
    os.makedirs(os.path.join(WORK, "sheets"), exist_ok=True)
    for s in range(0, len(todo), SHEET_N):
        batch = todo[s:s + SHEET_N]
        path = os.path.join(WORK, "sheets", f"sheet_{int(time.time())}_{s // SHEET_N:03d}.jpg")
        make_sheet(batch, path)
        labels, cost = claude_label(path, len(batch))
        rows = [{"id": cid, "label": labels[i], "source": "claude", "prompt": PROMPT_VERSION, "sheet": os.path.basename(path),
                 "ts": time.time()} for i, cid in enumerate(batch) if i in labels]
        append_jsonl(labels_path, rows)
        missing = len(batch) - len(rows)
        print(f"  sheet {s // SHEET_N}: {len(rows)} labelled{f', {missing} missing' if missing else ''} (notional ${cost})")


# ---------------------------------------------------------------- features + train

class Features:
    """MobileNetV2 (ONNX model zoo, Apache-2.0) ImageNet logits of a crop: a 1000-d description
    that already separates 'golden retriever' from 'teddy bear' / 'ball'. One stage, CPU, ~20 ms."""

    MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

    def __init__(self, path):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        self.sess = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
        self.inp = self.sess.get_inputs()[0].name

    def __call__(self, img):
        x = np.asarray(img.convert("RGB").resize((224, 224), Image.BILINEAR), dtype=np.float32) / 255.0
        x = ((x - self.MEAN) / self.STD).transpose(2, 0, 1)[None]
        return self.sess.run(None, {self.inp: x})[0].reshape(-1)


def fit_logreg(X, y, l2=1.0, iters=600, lr=0.1):
    w = np.zeros(X.shape[1], dtype=np.float64)
    b = 0.0
    pos = max(1, y.sum())
    neg = max(1, len(y) - y.sum())
    sw = np.where(y == 1, len(y) / (2 * pos), len(y) / (2 * neg))   # balance classes
    for _ in range(iters):
        p = 1 / (1 + np.exp(-(X @ w + b)))
        g = (p - y) * sw
        w -= lr * (X.T @ g / len(y) + l2 * w / len(y))
        b -= lr * g.mean()
    return w, b


def prf(y, pred):
    tp = int(((pred == 1) & (y == 1)).sum())
    fp = int(((pred == 1) & (y == 0)).sum())
    fn = int(((pred == 0) & (y == 1)).sum())
    tn = int(((pred == 0) & (y == 0)).sum())
    p = tp / max(1, tp + fp)
    r = tp / max(1, tp + fn)
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": round(p, 3), "recall": round(r, 3),
            "f1": round(2 * p * r / max(1e-9, p + r), 3)}


def train():
    manifest = {m["id"]: m for m in load_jsonl(os.path.join(WORK, "manifest.jsonl"))}
    labels = {}
    for r in load_jsonl(os.path.join(WORK, "labels.jsonl")):
        # precedence: owner (their own words in a report, via tools/report_agent.py) = human (app 👍/👎)
        # > review (a second look at one crop) > claude (sheet labeller)
        rank = {"owner": 2, "human": 2, "review": 1}
        if r["id"] not in labels or rank.get(r["source"], 0) >= rank.get(labels[r["id"]]["source"], 0):
            labels[r["id"]] = r
    items = [(manifest[i], 1.0 if r["label"] == "pet" else 0.0) for i, r in labels.items() if i in manifest]
    feats_path = os.path.join(WORK, "features.npz")
    cache = dict(np.load(feats_path)) if os.path.exists(feats_path) else {}
    fx = None
    for m, _ in items:
        if m["id"] not in cache:
            fx = fx or Features(os.path.join(MODELS, "mobilenetv2-12.onnx"))
            cache[m["id"]] = fx(Image.open(os.path.join(WORK, "crops", f"{m['id']}.jpg")))
    np.savez_compressed(feats_path, **cache)
    X = np.stack([cache[m["id"]] for m, _ in items]).astype(np.float64)
    y = np.array([lab for _, lab in items])
    yolo = np.array([m["yolo_score"] for m, _ in items])
    # split by day when there are >= 2 labelled days with the pet in them, else by hour
    groups = sorted({m["day"] for m, _ in items})
    key = (lambda m: m["day"]) if len(groups) >= 3 else (lambda m: m["day"] + m["hour"])
    gs = sorted({key(m) for m, _ in items})
    random.Random(7).shuffle(gs)
    test_g = set(gs[: max(1, len(gs) // 3)])
    test = np.array([key(m) in test_g for m, _ in items])
    dev = ~test
    mu, sd = X[dev].mean(0), X[dev].std(0) + 1e-6
    Z = (X - mu) / sd
    w, b = fit_logreg(Z[dev], y[dev])
    prob = 1 / (1 + np.exp(-(Z @ w + b)))
    # Free alternative (no training): ImageNet probability of any dog breed (classes 151-268).
    sm = np.exp(X - X.max(1, keepdims=True))
    sm /= sm.sum(1, keepdims=True)
    zs = sm[:, 151:269].sum(1)
    ths = np.round(np.arange(0.05, 0.96, 0.01), 2)
    th = max(ths, key=lambda t: (prf(y[dev], (prob[dev] >= t).astype(int))["f1"], -abs(t - 0.5)))
    base_th = max(ths, key=lambda t: prf(y[dev], (yolo[dev] >= t).astype(int))["f1"])
    zs_th = max(ths, key=lambda t: (prf(y[dev], (zs[dev] >= t).astype(int))["f1"], -abs(t - 0.4)))
    neg_max = float(zs[y == 0].max()) if (y == 0).any() else 0.0
    pos_min = float(zs[y == 1].min()) if (y == 1).any() else 1.0
    # Leave-one-group-out CV: every item scored by a model that never saw its day (or hour).
    gkey = np.array([key(m) for m, _ in items])
    oof = np.zeros(len(y))
    for G in set(gkey):
        d = gkey != G
        if len(set(y[d])) < 2:
            oof[~d] = 0.5
            continue
        m_, s_ = X[d].mean(0), X[d].std(0) + 1e-6
        w_, b_ = fit_logreg((X[d] - m_) / s_, y[d])
        oof[~d] = 1 / (1 + np.exp(-(((X[~d] - m_) / s_) @ w_ + b_)))
    cv_th = max(ths, key=lambda t: (prf(y, (oof >= t).astype(int))["f1"], -abs(t - 0.5)))
    with open(os.path.join(WORK, "cv_scores.json"), "w") as f:      # per-crop held-out scores, for tools/autopilot.py
        json.dump({"threshold": float(cv_th), "by": "day" if len(groups) >= 3 else "hour",
                   "items": {m["id"]: [round(float(p), 4), int(t), m["day"]] for (m, t), p in zip(items, oof)}}, f)
    zs_errors = {"toys_accepted": int(((zs >= 0.34) & (y == 0)).sum()), "pets_rejected": int(((zs < 0.34) & (y == 1)).sum())}
    acc = (oof >= cv_th) | ((zs >= ZEROSHOT_BACKUP) if ZEROSHOT_BACKUP is not None else False)   # what the watcher does
    cv_errors = {"toys_accepted": int((acc & (y == 0)).sum()), "pets_rejected": int((~acc & (y == 1)).sum())}
    # --allow-single-day: for a live failure of the zero-shot filter that can't wait for 3 days of data.
    # Splits by hour instead of day and accepts 30/15 labels; re-run without it once 3 days exist.
    single = "--allow-single-day" in sys.argv
    min_days, min_pos, min_neg = (1, 30, 15) if single else (3, 40, 20)
    enough = y.sum() >= min_pos and (len(y) - y.sum()) >= min_neg and len(groups) >= min_days and \
        sum(cv_errors.values()) < sum(zs_errors.values())
    report = {
        "items": len(items), "pet": int(y.sum()), "not_pet": int(len(y) - y.sum()),
        "split": f"by {'day' if len(groups) >= 3 else 'hour'}: dev {int(dev.sum())} / test {int(test.sum())}",
        "verifier_threshold": float(th),
        "cv": {"by": "day" if len(groups) >= 3 else "hour", "threshold": float(cv_th), "logreg_errors": cv_errors,
               "zeroshot_0.34_errors": zs_errors,
               "toy_max": round(float(oof[y == 0].max()), 3) if (y == 0).any() else None,
               "pet_min": round(float(oof[y == 1].min()), 3) if (y == 1).any() else None},
        "verifier_test": prf(y[test], (prob[test] >= th).astype(int)),
        "yolox_only_current_0.30_test": prf(y[test], (yolo[test] >= 0.30).astype(int)),
        "yolox_only_best_threshold": float(base_th),
        "yolox_only_best_test": prf(y[test], (yolo[test] >= base_th).astype(int)),
        "zeroshot_dog_threshold": float(zs_th),
        "zeroshot_test": prf(y[test], (zs[test] >= zs_th).astype(int)),
        "zeroshot_gap_all_labels": {"not_pet_max": round(neg_max, 3), "pet_min": round(pos_min, 3)},
        "mode_chosen": "logreg" if enough else "zeroshot",
        "why": (f"cross-validated by {'day' if len(groups) >= 3 else 'hour (--allow-single-day)'}: logreg errors "
                f"{cv_errors} vs zero-shot {zs_errors}") if enough else
               "too few labels, or the trained model is not better than zero-shot on held-out data (need >=40 pet, >=20 not, >=3 days or --allow-single-day); using the untrained baseline",
        "trained_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    print(json.dumps(report, indent=1))
    if enough:
        # Final model on every label; threshold from the out-of-fold (held-out) scores.
        mu, sd = X.mean(0), X.std(0) + 1e-6
        w, b = fit_logreg((X - mu) / sd, y)
        out = {"mode": "logreg", "mean": mu.tolist(), "std": sd.tolist(), "w": w.tolist(), "b": float(b),
               "zeroshot_backup": ZEROSHOT_BACKUP, "classes": [151, 268],
               "threshold": float(cv_th), "feature_model": "mobilenetv2-12.onnx", "report": report}
    else:
        # midpoint of the gap between the classes when they separate, else the dev-fitted threshold
        zt = round((neg_max + pos_min) / 2, 2) if pos_min > neg_max else float(zs_th)
        report["zeroshot_threshold_used"] = zt
        out = {"mode": "zeroshot", "classes": [151, 268], "threshold": zt, "feature_model": "mobilenetv2-12.onnx",
               "report": report}
    with open(os.path.join(WORK, "verifier.json"), "w") as f:
        json.dump(out, f)
    errs = [(m["id"], m["frame"], round(float(p), 2), int(t)) for (m, t), p in zip(items, prob) if (p >= th) != bool(t)]
    print(f"misclassified ({len(errs)}):", errs[:20])


def deploy():
    v = os.path.join(WORK, "verifier.json")
    shutil.copy(v, os.path.join(MODELS, "verifier.json"))   # so later install.sh runs keep it
    subprocess.run(["scp", "-q", "-i", KEY, v, os.path.join(MODELS, "mobilenetv2-12.onnx"), f"{HOST}:/tmp/"], check=True)
    print(ssh("sudo install -m 644 /tmp/verifier.json /tmp/mobilenetv2-12.onnx /opt/petcam/models/ "
              "&& sudo systemctl restart petcam-watch && sleep 3 && systemctl is-active petcam-watch"))


if __name__ == "__main__":
    os.makedirs(WORK, exist_ok=True)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    steps = {"collect": [collect], "label": [label], "train": [train], "deploy": [deploy],
             "all": [collect, label, train]}[cmd]
    for step in steps:
        step()
