"""Event clips on ffprobe 6.1 can have correct PTS but constant, guessed durations."""
import copy
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server"))
import clipmedia  # noqa: E402


def box(code, data):
    return struct.pack(">I4s", len(data) + 8, code) + data


def recording(deltas):
    """Synthetic MP4 timing tables and the corresponding older ffprobe reading."""
    scale = 90000
    runs = b"".join(struct.pack(">II", 1, d) for d in deltas)
    stts = box(b"stts", struct.pack(">II", 0, len(deltas)) + runs)
    mdhd = box(b"mdhd", bytes(12) + struct.pack(">II", scale, sum(deltas)) + bytes(4))
    hdlr = box(b"hdlr", bytes(8) + b"vide" + bytes(12))
    mdia = box(b"mdia", mdhd + hdlr + box(b"minf", box(b"stbl", stts)))
    data = box(b"ftyp", b"isom") + box(b"moov", box(b"trak", mdia))
    packets = []
    t = 0
    for delta in deltas:
        pts = f"{t / scale:.6f}"
        packets.append(dict(stream_index=0, pts_time=pts, dts_time=pts, duration_time="0.040000", flags="___"))
        t += delta
    duration = str(t / scale)
    video = dict(index=0, codec_type="video", codec_name="h264", start_time="0", duration=duration)
    return data, dict(packets=packets, streams=[video], format=dict(duration=duration, start_time="0"))


class ClipTimingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.mp4"
        data, self.media = recording([3000, 3000, 6000, 3000, 3000] * 20)
        self.path.write_bytes(data)

    def read(self):
        with patch.object(clipmedia, "_probe_json", side_effect=lambda *_: copy.deepcopy(self.media)) as probe:
            media = clipmedia.probe(self.path)
        return media, probe.call_count

    def test_constant_duration_probe_uses_verified_sample_timing(self):
        media, count = self.read()
        self.assertAlmostEqual(clipmedia.validate_video_timeline(media)["packet_coverage_s"], 4, places=4)
        self.assertEqual(count, 1)
        self.assertNotIn("packets", media)

    def test_single_probe_filters_audio_out_of_coverage(self):
        _, self.media = recording([3600] * 100)
        self.media["packets"].append(dict(stream_index=1, pts_time="0", duration_time="4", flags="K__"))
        media, count = self.read()
        self.assertEqual(count, 1)
        self.assertEqual(media["video_timeline"]["usable_packets"], 100)

    def test_missing_or_discarded_packets_never_gain_coverage_from_the_time_table(self):
        for remove in (True, False):
            with self.subTest(remove=remove):
                _, self.media = recording([3000, 3000, 6000, 3000, 3000] * 20)
                if remove:
                    del self.media["packets"][10:20]
                else:
                    for pkt in self.media["packets"][10:20]:
                        pkt["flags"] = "_D_"
                with self.assertRaisesRegex(ValueError, "video packets"):
                    clipmedia.validate_video_timeline(self.read()[0])

    def test_damaged_table_does_not_license_inferred_coverage(self):
        for data in (b"", self.path.read_bytes()[:-5],
                     self.path.read_bytes().replace(struct.pack(">II", 1, 6000), struct.pack(">II", 2**31, 6000)),
                     recording([3000, 3000, 3000, 6000, 3000] * 20)[0]):
            with self.subTest(length=len(data)):
                self.path.write_bytes(data)
                with self.assertRaisesRegex(ValueError, "video packets"):
                    clipmedia.validate_video_timeline(self.read()[0])

    def test_timeout_is_not_an_intrinsic_property_of_identical_bytes(self):
        _, self.media = recording([3600] * 100)
        valid, _ = self.read()
        output = self.path.with_name("event.mp4")
        receipt = self.path.with_suffix(".json")
        with patch.object(clipmedia, "probe", side_effect=[TimeoutError("probe timed out"), valid]) as probe, \
                patch.object(clipmedia.time, "sleep"):
            result = clipmedia.collect_recording(lambda: b"x" * 20000, output, 4, receipt, keep="complete")
        self.assertEqual(probe.call_count, 2)
        self.assertTrue(result["duration_complete"])
        self.assertEqual(output.read_bytes(), b"x" * 20000)
        self.assertEqual(len(json.loads(receipt.read_text())["attempts"]), 2)

    def test_attempt_name_collision_does_not_delete_a_previous_capture(self):
        output = self.path.with_name("event.mp4")
        prior = self.path.with_name("event.attempt-1.mp4")
        prior.write_bytes(b"earlier evidence")
        with patch.object(clipmedia, "probe", side_effect=ValueError("invalid clip")), \
                patch.object(clipmedia.time, "sleep"):
            result = clipmedia.collect_recording(lambda: b"x" * 20000, output, 4, self.path.with_suffix(".json"),
                                                 keep="complete")
        self.assertFalse(result["duration_complete"])
        self.assertEqual(prior.read_bytes(), b"earlier evidence")

    def test_concurrent_source_is_never_overwritten(self):
        output = self.path.with_name("event.mp4")
        _, self.media = recording([3600] * 100)
        valid, _ = self.read()

        def fetch():
            output.write_bytes(b"concurrent capture")
            return b"x" * 20000

        with patch.object(clipmedia, "probe", return_value=valid), self.assertRaises(FileExistsError):
            clipmedia.collect_recording(fetch, output, 4, self.path.with_suffix(".json"), keep="complete")
        self.assertEqual(output.read_bytes(), b"concurrent capture")
        self.assertFalse(list(output.parent.glob("event.attempt-*.mp4")))


if __name__ == "__main__":
    unittest.main()
