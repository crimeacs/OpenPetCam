"""A preview, playing video and the first visible pet box have different clocks."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from morning_connection_test import _run_live_js

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_CONFIG", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "tools"))
import app
import usage


class PhoneMetrics(unittest.TestCase):
    def test_one_privacy_snapshot_per_page_and_no_cached_state(self):
        handler = Mock(path="/")
        handler.authed.return_value = True
        handler.session_headers.return_value = {}
        active = dict(requested=False, confirmed=True, phase="active")
        paused = dict(requested=True, confirmed=True, phase="paused")
        with patch.object(app, "privacy_status", side_effect=[active, paused]):
            app.Handler.do_GET(handler)
            page = handler.send.call_args.args[1].decode()
            self.assertIn('const INITIAL_PRIVACY = {"requested":false', page)
            self.assertIn('"privacy":{"requested":false', page)
            app.Handler.do_GET(handler)
            page = handler.send.call_args.args[1].decode()
            self.assertNotIn('"requested":false', page)
            self.assertIn('"privacy":{"requested":true', page)

    def test_box_time_counts_the_visible_wait_and_ends_with_the_view(self):
        result = _run_live_js("""
await startLive(); now += 150; $("live-poster").onload();
now += 300; document.hidden = true; liveHidden();
now += 4000; document.hidden = false; liveShown(); await flush();
now += 250; $("live").onplaying();
now += 100; firstPetBox(); now += 200; firstPetBox();
document.hidden = true; liveHidden(); now += 500;
document.hidden = false; liveShown(); await flush();
now += 300; $("live").onplaying(); now += 200;
privacyBlocksLive = true; pauseLive(); firstPetBox();
console.log(JSON.stringify(events.filter(e => e.name === "live_pet_box").map(e=>[e.detail.k,e.ms])));
""")
        self.assertEqual(result, [["load", 800]])

    def test_usage_excludes_reconnects_and_keeps_preview_only_starts(self):
        def event(name, kind, ms, **extra):
            return [1000., "device", "ui", name, ms, 1, json.dumps(dict(k=kind, **extra))]
        rows = [event("live_first_picture", "load", 150, source="preview"),
                event("live_first_picture", "load", 200, source="preview"),
                event("live_first_frame", "load", 30, start_ms=550),
                event("live_pet_box", "load", 700),
                event("live_first_picture", "resume", 90, source="video"),
                event("live_first_frame", "resume", 60, start_ms=90),
                event("live_first_frame", "re", 5, start_ms=40)]
        with patch.object(usage, "fetch", return_value=rows):
            views = usage.report()["video"]["views"]
        self.assertEqual(views["load"]["picture"], {"n": 2, "p50_ms": 200, "p90_ms": 200})
        self.assertEqual(views["load"]["playing"]["p50_ms"], 550)
        self.assertEqual(views["load"]["pet_box"]["p50_ms"], 700)
        self.assertEqual(views["resume"]["playing"]["p50_ms"], 90)
        self.assertIsNone(views["resume"]["pet_box"]["p50_ms"])


if __name__ == "__main__":
    unittest.main()
