"""Create checked browser MP4 copies without changing the source recording, and keep the media folders
from filling the disk (the disk guard at the end of this file)."""
import json
import hashlib
import math
import os
import shutil
from pathlib import Path
import struct
import subprocess
import tempfile
import time

VIDEO_TOLERANCE_S = .25
PROBE_TIMEOUT_S = 45  # allow scheduling delays on burst-limited hosts before re-fetching an entire recording


def _finite(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"video timeline has no valid {label}") from None
    if not math.isfinite(number):
        raise ValueError(f"video timeline has non-finite {label}")
    return number


def _video_metadata(media):
    video = next((s for s in media.get("streams", []) if s.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError("recording has no video stream")
    container = _finite(media.get("format", {}).get("duration"), "container duration")
    duration = _finite(video.get("duration"), "stream duration")
    start = _finite(video.get("start_time"), "stream start")
    container_start = _finite(media.get("format", {}).get("start_time", 0), "container start")
    if container <= 0 or duration <= 0:
        raise ValueError("video timeline duration must be positive")
    if abs(start - container_start) > VIDEO_TOLERANCE_S or abs(start + duration - container_start - container) > VIDEO_TOLERANCE_S:
        raise ValueError("video timeline does not cover the container window")
    return {"container_duration_s": container, "video_duration_s": duration,
            "video_start_s": start, "video_end_s": start + duration}


def validate_video_timeline(media):
    """Require actual non-discarded video packets across the declared window, not audio duration.

    This verifies relative media coverage only. It cannot establish the absolute
    capture time or recover frames missing from the recording.
    """
    result = _video_metadata(media)
    packets = media.get("video_timeline") or {}
    if packets.get("usable_packets", 0) < 2 or packets.get("unique_pts", 0) < 2 or packets.get("invalid_packets", 0):
        raise ValueError("video timeline lacks valid distinct presentation packets")
    first = _finite(packets.get("first_pts_s"), "first packet time")
    last = _finite(packets.get("last_end_s"), "last packet end")
    covered = _finite(packets.get("covered_duration_s"), "packet coverage")
    gap = _finite(packets.get("largest_gap_s"), "packet gap")
    if first - result["video_start_s"] > VIDEO_TOLERANCE_S or result["video_end_s"] - last > VIDEO_TOLERANCE_S \
            or covered < result["video_duration_s"] - VIDEO_TOLERANCE_S or gap > VIDEO_TOLERANCE_S:
        raise ValueError("video packets do not cover the declared video window")
    return dict(result, packet_coverage_s=covered, largest_packet_gap_s=gap)


def audio_window_status(media):
    """Audio is optional; when present, report its own stream window independently.

    Start/end metadata coverage is not proof of gap-free audio packets. Absent
    audio is explicit None, so a deliberate video-only source remains usable.
    """
    audio = next((s for s in media.get("streams", []) if s.get("codec_type") == "audio"), None)
    result = {"audio_present": audio is not None, "audio_window_complete": None,
              "coverage_basis": "stream start/end metadata; internal packet continuity not verified"}
    if audio is None:
        return result
    result["audio_window_complete"] = False
    try:
        duration = _finite(audio.get("duration"), "audio stream duration")
        start = _finite(audio.get("start_time"), "audio stream start")
        total = _finite(media.get("format", {}).get("duration"), "container duration")
        origin = _finite(media.get("format", {}).get("start_time", 0), "container start")
        result.update(audio_duration_s=duration, audio_start_s=start, audio_end_s=start + duration)
        result["audio_window_complete"] = bool(duration > 0 and total > 0 and abs(start - origin) <= VIDEO_TOLERANCE_S
                                               and abs(start + duration - origin - total) <= VIDEO_TOLERANCE_S)
    except ValueError as exc:
        result["error"] = str(exc)
    return result


def _probe_json(args, max_bytes):
    # Spool bounded diagnostic output to disk rather than accumulating unbounded
    # packet JSON in the watcher. Both output size and wall time are checked.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(["ffprobe", "-v", "error", *args], stdout=stdout, stderr=stderr)
        deadline = time.monotonic() + PROBE_TIMEOUT_S
        try:
            while True:
                if os.fstat(stdout.fileno()).st_size > max_bytes or os.fstat(stderr.fileno()).st_size > 256_000:
                    raise ValueError("video probe exceeded bounded diagnostic output")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"video probe exceeded {PROBE_TIMEOUT_S} seconds")
                try:
                    code = process.wait(timeout=min(.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    pass
            if code:
                raise ValueError(f"video probe failed with exit code {code}")
            stdout.seek(0)
            data = stdout.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("video probe exceeded bounded diagnostic output")
            return json.loads(data)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def write_receipt(path, value):
    path = Path(path)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".capture-", delete=False) as out:
        json.dump(value, out, indent=2)
        temp = out.name
    os.replace(temp, path)


def _drop(path):
    try:
        Path(path).unlink()
    except OSError:
        pass        # best effort (already gone, or unremovable); the receipt still records what was attempted


def collect_recording(fetch, source, expected_duration, receipt_path, keep="all"):
    """Try three bounded caller-supplied fetches; keep every media attempt and its provenance.

    keep="all" (reports): every attempt file stays, and the best is also linked as `source`.
    keep="complete" (event clips): at most one media file per capture. A complete capture becomes `source` and the
    other attempts are deleted; a capture that is not complete leaves no media at all, only the receipt with each
    attempt's size, hash and durations. 2026-11-16: every event capture was rejected and its three retries were all
    kept (~6 MB each, ~20 events a day), which filled the disk.

    A sufficient duration does not establish an absolute timestamp mapping. The
    requested MediaMTX range remains an explicit assumption, even for a full file.
    """
    source = Path(source)
    expected_duration = float(expected_duration)
    if not math.isfinite(expected_duration) or expected_duration <= 0:
        raise ValueError("invalid requested recording duration")
    if source.exists():
        raise FileExistsError("recording sources must be preserved")
    source.parent.mkdir(parents=True, exist_ok=True)
    attempts, best, seen = [], None, {}
    lean = keep == "complete"
    for number, delay in enumerate((0, 4, 12), 1):
        if delay:
            time.sleep(delay)
        attempt = {"number": number, "at": time.time()}
        name = source.with_name(f"{source.stem}.attempt-{number}{source.suffix}")
        data = None
        created = False
        try:
            data = fetch()
            if not isinstance(data, bytes) or len(data) < 10000:
                raise ValueError("recording is empty or too small")
            nbytes = len(data)
            digest = hashlib.sha256(data).hexdigest()
            if lean and digest in seen:
                data = None
                # The same bytes probe the same way: nothing to learn from writing them again.
                attempt.update(bytes=nbytes, sha256=digest, same_as=seen[digest],
                               error=f"identical to attempt {seen[digest]}; not written")
                attempts.append(attempt)
                continue
            with name.open("xb") as out:
                created = True
                out.write(data)
            data = None
            attempt.update(file=name.name, bytes=nbytes, sha256=digest)
            seen[digest] = number
            try:
                media = probe(name)
            except TimeoutError:
                # A timeout says nothing about the bytes. Permit the next bounded retry.
                del seen[digest]
                raise
            video = next((s for s in media.get("streams", []) if s.get("codec_type") == "video"), {})
            attempt.update(container_duration_s=media.get("format", {}).get("duration"),
                           video_duration_s=video.get("duration"), video_window_complete=False)
            audio = audio_window_status(media)
            attempt.update(audio)
            timeline = validate_video_timeline(media)
            duration = timeline["video_duration_s"]
            video_complete = expected_duration - .5 <= duration <= expected_duration + 2.5
            complete = video_complete and audio["audio_window_complete"] is not False
            attempt.update(duration_s=duration, duration_complete=complete, video_window_complete=video_complete,
                           video_timeline=timeline)
            quality = (complete, duration, audio.get("audio_duration_s", 0))
            if best is None or quality > (best["duration_complete"], best["duration_s"], best.get("audio_duration_s", 0)):
                best = dict(attempt)
            attempts.append(attempt)
            if complete:
                break
            if lean:
                _drop(name)           # an incomplete file never becomes the clip: at most one on disk at a time
        except Exception as exc:  # noqa: BLE001 - each failed bounded attempt stays auditable
            data = None
            attempt["error"] = str(exc)
            attempts.append(attempt)
            if lean and created:
                _drop(name)           # also a partly written file (e.g. ENOSPC mid-write)
    result = {"schema": "openpetcam.clip-capture.v1", "attempts": attempts,
              "requested_duration_s": expected_duration, "duration_complete": bool(best and best["duration_complete"]),
              "observed_duration_s": best["duration_s"] if best else None,
              "video_window_complete": bool(best and best["video_window_complete"]),
              "observed_video_duration_s": best["duration_s"] if best else None,
              "audio_present": best["audio_present"] if best else None,
              "audio_window_complete": best["audio_window_complete"] if best else None,
              "observed_audio_duration_s": best.get("audio_duration_s") if best else None,
              "absolute_window_verified": False, "range_provenance": "requested MediaMTX range; absolute timestamps not independently verified",
              "source_file": source.name if best else None, "source_sha256": best["sha256"] if best else None}
    if keep == "complete":
        winner = best["file"] if best and best["duration_complete"] else None
        for attempt in attempts:
            if attempt.get("file") and attempt["file"] != winner:
                attempt["removed"] = True
        if winner:
            # Only a complete recording ends the loop early. Its compact stream and
            # packet summary can be reused for conversion after a hash check.
            result["source_media"] = media
            # Publish without overwriting a source created during the fetch.
            try:
                os.link(source.parent / winner, source)
            finally:
                _drop(source.parent / winner)
        else:
            result.update(source_file=None, source_sha256=None, media_removed=True)
    elif best:
        os.link(source.parent / best["file"], source)
    write_receipt(receipt_path, result)
    return result


def _mp4_child(f, bounds, kind):
    """Return the payload bounds of a direct child in a small, non-fragmented MP4."""
    pos, end = bounds
    while pos + 8 <= end:
        f.seek(pos)
        length, code = struct.unpack(">I4s", f.read(8))
        if length < 8 or pos + length > end:
            break  # unsupported or malformed size, including extended boxes
        if code == kind:
            return pos + 8, pos + length
        pos += length
    raise ValueError("missing MP4 timing box")


def _correct_packet_durations(path, packets):
    """ffprobe 6.1 reports a flat 40 ms on camera MP4s with 33/67 ms samples.

    Use the first track's actual sample durations only when every decode and
    presentation timestamp independently agrees with the MP4 time-to-sample
    table. Never infer coverage across missing packets or use discarded frames.
    """
    if not packets or len({p.get("duration_time") for p in packets}) != 1:
        return
    try:
        nominal = _finite(packets[0].get("duration_time"), "packet duration")
        if nominal <= 0 or any(p.get("pts_time") != p.get("dts_time") for p in packets):
            return
        with open(path, "rb") as f:
            bounds = (0, os.fstat(f.fileno()).st_size)
            for code in (b"moov", b"trak", b"mdia"):
                bounds = _mp4_child(f, bounds, code)
            start, end = _mp4_child(f, bounds, b"hdlr")
            if end - start < 12 or f.read(12)[8:] != b"vide":
                return
            start, end = _mp4_child(f, bounds, b"mdhd")
            if end - start < 16:
                return
            header = f.read(16)
            scale = int.from_bytes(header[12:16], "big")
            if header[0] != 0 or not scale:
                return
            for code in (b"minf", b"stbl", b"stts"):
                bounds = _mp4_child(f, bounds, code)
            start, end = bounds
            if not 8 <= end - start <= 8 + 8 * len(packets):
                return
            version, runs = struct.unpack(">II", f.read(8))
            if version != 0 or runs * 8 != end - start - 8:
                return
            durations = []
            for count, delta in struct.iter_unpack(">II", f.read(runs * 8)):
                if not count or count > len(packets) - len(durations) or not 0 < delta / scale <= VIDEO_TOLERANCE_S:
                    return
                durations.extend([delta / scale] * count)
        if len(durations) != len(packets):
            return
        pts = [_finite(p.get("pts_time"), "packet time") for p in packets]
        if any(abs(b - a - dt) > .000002 for a, b, dt in zip(pts, pts[1:], durations)):
            return  # ffprobe renders timestamps to six decimal places
        for packet, duration in zip(packets, durations):
            packet["duration_time"] = duration
    except (OSError, ValueError, struct.error):
        return  # keep the original ffprobe evidence for the normal checks


def probe(path):
    # One bounded demux for metadata and packets. Starting a second ffprobe and
    # repeating full stream analysis can exhaust the probe deadline under load.
    media = _probe_json(["-threads", "1", "-analyzeduration", "1000000", "-probesize", "500000",
                         "-show_packets", "-show_entries", "format=duration,start_time:"
                         "stream=index,codec_type,codec_name,width,height,pix_fmt,duration,start_time,nb_frames:"
                         "packet=stream_index,pts_time,dts_time,duration_time,flags",
                         "-of", "json=compact=1", str(path)], 8_000_000)
    packets = media.pop("packets", [])
    try:
        timeline = _video_metadata(media)
    except ValueError as exc:
        # Reject obvious malformed/short video before converting.
        media["video_timeline_error"] = str(exc)
        return media
    index = next(s["index"] for s in media["streams"] if s.get("codec_type") == "video")
    packets = [p for p in packets if p.get("stream_index") == index]
    _correct_packet_durations(path, packets)
    intervals, invalid = [], 0
    for packet in packets:
        if "D" in packet.get("flags", ""):
            continue  # MP4 edit-list preroll/discard packets do not provide visible footage
        try:
            start = _finite(packet.get("pts_time"), "packet presentation time")
            duration = _finite(packet.get("duration_time"), "packet duration")
            if duration <= 0:
                raise ValueError("video packet duration must be positive")
            end = min(timeline["video_end_s"], start + duration)
            start = max(timeline["video_start_s"], start)
            if end > start:
                intervals.append((start, end))
        except ValueError:
            invalid += 1
    covered = gap = 0.0
    edge = timeline["video_start_s"]
    for start, end in sorted(intervals):
        gap = max(gap, start - edge)
        covered += max(0.0, end - max(edge, start))
        edge = max(edge, end)
    gap = max(gap, timeline["video_end_s"] - edge)
    media["video_timeline"] = {"total_packets": len(packets), "usable_packets": len(intervals),
                               "invalid_packets": invalid, "unique_pts": len({start for start, _ in intervals}),
                               "first_pts_s": min((start for start, _ in intervals), default=None),
                               "last_end_s": max((end for _, end in intervals), default=None),
                               "covered_duration_s": covered, "largest_gap_s": gap}
    return media


def browser_copy(source, output, *, receipt=None):
    """Copy H.264 video, encode AAC audio, check the result, then publish atomically."""
    source, output = Path(source), Path(output)
    if source.resolve() == output.resolve() or output.exists():
        raise FileExistsError("source and existing outputs must be preserved")
    if receipt and receipt.get("source_media"):
        digest = hashlib.sha256()
        with source.open("rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != receipt["source_sha256"]:
            raise ValueError("clip changed since capture")
        before = receipt["source_media"]
    else:
        before = probe(source)
    video = next((s for s in before["streams"] if s["codec_type"] == "video"), None)
    if video is None or video["codec_name"] != "h264":
        raise ValueError("browser clip requires an H.264 source video")
    old_timeline = validate_video_timeline(before)
    audio = any(s["codec_type"] == "audio" for s in before["streams"])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".clip-", dir=output.parent) as tmp:
        candidate = Path(tmp) / "browser.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-i", str(source),
                        "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac",
                        "-b:a", "96k", "-threads", "1", "-movflags", "+faststart", str(candidate)],
                       capture_output=True, timeout=90, check=True)
        after = probe(candidate)
        new_timeline = validate_video_timeline(after)
        streams = after["streams"]
        if not any(s["codec_type"] == "video" and s["codec_name"] == "h264" for s in streams):
            raise ValueError("browser copy lost H.264 video")
        if audio and not any(s["codec_type"] == "audio" and s["codec_name"] == "aac" for s in streams):
            raise ValueError("browser copy lost AAC audio")
        if abs(new_timeline["container_duration_s"] - old_timeline["container_duration_s"]) > VIDEO_TOLERANCE_S \
                or abs(new_timeline["video_duration_s"] - old_timeline["video_duration_s"]) > VIDEO_TOLERANCE_S:
            raise ValueError("browser copy duration differs from source")
        os.chmod(candidate, 0o644)
        os.link(candidate, output)  # atomic and refuses a concurrently created destination
    source_audio, output_audio = audio_window_status(before), audio_window_status(after)
    return {"source": before, "output": after, "video_reencoded": False,
            "source_audio": source_audio, "output_audio": output_audio,
            "full_av_window_complete": source_audio["audio_window_complete"] is not False
                                       and output_audio["audio_window_complete"] is not False}


# ---------------------------------------------------------------- disk guard
# Keep the camera services from filling the disk, and working when it is nearly full.
#
# Two pieces, shared by watch.py and app.py:
#
# - FreeSpace: below DISK_MIN_FREE (the larger of DISK_MIN_FREE_FRAC of the filesystem and DISK_MIN_FREE_BYTES), the
#   optional writes (event clips, candidates/ crops, snaps/, report clips) are skipped and counted, with at most one log
#   line per LOG_EVERY s. It never raises: if the free space cannot be read, writes are allowed (the old behaviour).
#   Live view, detection and the database are never gated by it.
# - prune_pass: the existing retention rules (watch.RETAIN, reports kept REPORT_DAYS), applied a few files at a time on a
#   timer instead of only once a night, at most `budget` deletions per pass so it cannot spike the CPU. It deletes only
#   entries whose date-named folder or file is older than its retention window, plus the oldest clips beyond the existing
#   clips_gb cap. Nothing outside those rules is touched. Each pass writes a heartbeat that alert.py checks.
#
# 2026-11-16: the disk reached 100% (failed event clips kept 3 times each), the watcher exit-looped on `disk I/O error`
# and the CPU credits drained. Measured with the simulation in tests/server/disk_guard_test.py.

DISK_MIN_FREE_FRAC = 0.05
DISK_MIN_FREE_BYTES = 500_000_000
CHECK_EVERY = 10.0       # s between statvfs reads (cheap, but called on every optional write)
LOG_EVERY = 60.0         # s: one "disk low" line per minute at most
PRUNE_EVERY = 600.0      # s between retention passes
PRUNE_BUDGET = 200       # files (or empty folders) deleted per pass at most
REPORT_DAYS = 60         # "Something wrong?" reports, as in watch.housekeeping


def min_free(total):
    return max(DISK_MIN_FREE_FRAC * total, DISK_MIN_FREE_BYTES)


class FreeSpace:
    def __init__(self, path, log=print, clock=time.time, usage=shutil.disk_usage):
        self.path, self.log, self.clock, self.usage = path, log, clock, usage
        self.checked = -1e18
        self.low = False
        self.free = None
        self.skipped = {}
        self.last_log = -1e18

    def refresh(self):
        t = self.clock()
        if t - self.checked < CHECK_EVERY:
            return self.low
        self.checked = t
        try:
            u = self.usage(self.path)
            self.free = u.free
            self.low = u.free < min_free(u.total)
        except (OSError, ValueError, AttributeError):
            self.low = False
        return self.low

    def ok(self, kind):
        """True when an optional write of `kind` may go ahead. False (counted, logged once a minute) below the floor."""
        try:
            if not self.refresh():
                return True
            self.skipped[kind] = self.skipped.get(kind, 0) + 1
            t = self.clock()
            if t - self.last_log >= LOG_EVERY:
                self.last_log = t
                mb = None if self.free is None else round(self.free / 1e6)
                self.log("disk low:", f"{mb} MB free; skipped so far", dict(self.skipped))
            return False
        except Exception:  # noqa: BLE001 - the guard must never take the caller down
            return True


def _older_entries(root, keep_days, now, width=10, fmt="%Y-%m-%d"):
    """Top-level names in root whose date prefix is older than keep_days (the prune_dirs rule)."""
    if not os.path.isdir(root):
        return []
    cutoff = time.strftime(fmt, time.localtime(now - keep_days * 86400))
    out = []
    for name in sorted(os.listdir(root)):
        prefix = name[:width]
        if fmt == "%Y%m%d" and not prefix.isdigit():
            continue
        if prefix < cutoff:
            out.append(os.path.join(root, name))
    return out


def _remove_some(path, budget):
    """Delete up to `budget` files under path (then the emptied folders). Returns the number of deletions."""
    if budget <= 0:
        return 0
    if not os.path.isdir(path) or os.path.islink(path):
        try:
            os.remove(path)
            return 1
        except OSError:
            return 0
    done = 0
    for root, dirs, files in os.walk(path, topdown=False):
        for n in files:
            if done >= budget:
                return done
            try:
                os.remove(os.path.join(root, n))
                done += 1
            except OSError:
                pass
        for n in dirs:
            p = os.path.join(root, n)
            if os.path.islink(p):
                if done >= budget:
                    return done
                try:
                    os.remove(p)
                    done += 1
                except OSError:
                    pass
    if done < budget:
        try:
            os.rmdir(path)      # only when empty; a later pass finishes a folder that is not
            done += 1
        except OSError:
            pass
    return done


def _clips_over_cap(clips, limit_gb, budget):
    """The existing clips_gb rule: oldest files first until the folder is under the cap."""
    files = []
    for root, _, names in os.walk(clips):
        for n in names:
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, p))
    total = sum(f[1] for f in files)
    done = 0
    for _, size, p in sorted(files):
        if total <= limit_gb * 1e9 or done >= budget:
            break
        try:
            os.remove(p)
            done += 1
        except OSError:
            pass
        total -= size
    return done


def prune_pass(dirs, retain, now=None, budget=PRUNE_BUDGET, heartbeat=None, guard=None):
    """One bounded pass over the retention rules. dirs: {"snaps","candidates","clips","reports"} -> path.
    Returns {"deleted": n, "per": {...}, "t": now} plus, with a FreeSpace `guard`, disk_low/free_mb/skipped; writes
    that as JSON to `heartbeat` when given (alert.py reads its age and disk_low)."""
    now = time.time() if now is None else now
    plan = [("snaps", retain["snaps_days"], 10, "%Y-%m-%d"),
            ("candidates", retain["clips_days"], 10, "%Y-%m-%d"),   # as in housekeeping: candidates follow clips_days
            ("clips", retain["clips_days"], 10, "%Y-%m-%d"),
            ("reports", REPORT_DAYS, 8, "%Y%m%d")]
    per, left = {}, budget
    for key, days, width, fmt in plan:
        root = dirs.get(key)
        if not root:
            continue
        n = 0
        for path in _older_entries(root, days, now, width, fmt):
            if left - n <= 0:
                break
            n += _remove_some(path, left - n)
        per[key] = n
        left -= n
    if dirs.get("clips") and "clips_gb" in retain and left > 0:
        n = _clips_over_cap(dirs["clips"], retain["clips_gb"], left)
        per["clips_cap"] = n
        left -= n
    result = {"deleted": budget - left, "per": per, "t": now}
    if guard is not None:
        guard.checked = -1e18                    # a fresh reading for the heartbeat
        result.update(disk_low=bool(guard.refresh()), free_mb=None if guard.free is None else round(guard.free / 1e6),
                      skipped=dict(guard.skipped))
    if heartbeat:
        try:
            tmp = heartbeat + ".tmp"
            with open(tmp, "w") as f:
                json.dump(result, f)
            os.replace(tmp, heartbeat)
        except OSError:
            pass            # a disk too full for this small file shows up as a stale heartbeat in alert.py
    return result
