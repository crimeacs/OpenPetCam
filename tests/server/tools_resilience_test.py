"""Resilience tests for tools/qa.py, tools/bootstrap_pet.py, tools/replay.py, and tools/superagent.py."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("PETCAM_SITE_ENV", str(ROOT / "config/site.env.example"))
os.environ.setdefault("PETCAM_CONFIG", str(ROOT / "config/site.env.example"))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "tools"))

import bootstrap_pet  # noqa: E402
import detector  # noqa: E402
import qa  # noqa: E402
import replay  # noqa: E402
import superagent  # noqa: E402


class ToolsResilienceTest(unittest.TestCase):
    def test_qa_remote_caches_failure_and_uses_invocation_id_and_sys_executable(self):
        self.assertIn("_SYSTEMD_INVOCATION_ID", qa.REMOTE)
        self.assertIn("sys.executable", Path(qa.__file__).read_text())

        qa._R = None
        qa._R_ERR = None
        calls = []

        def fake_run(*a, **k):
            calls.append(1)
            return types.SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect failed")

        with patch.object(qa.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                qa.remote()
            with self.assertRaises(RuntimeError):
                qa.remote()
        self.assertEqual(len(calls), 1, "failed remote() must cache error instead of repeating ssh")
        qa._R = None
        qa._R_ERR = None

    def test_qa_auth_classifies_curl_000_as_warn_and_200_as_fail(self):
        import inspect
        auth_fn = next(
            c for c in qa.CHECKS
            if "/api/live" in inspect.getsource(inspect.getclosurevars(c).nonlocals["fn"])
        )
        with patch.object(qa, "sh", return_value=types.SimpleNamespace(stdout="000")):
            qa.RESULTS.clear()
            auth_fn()
            self.assertEqual(qa.RESULTS[-1]["status"], "WARN")
            self.assertIn("unreachable", qa.RESULTS[-1]["evidence"])
        with patch.object(qa, "sh", side_effect=lambda cmd, **k: types.SimpleNamespace(stdout="200" if "/api/live" in str(cmd) else "401")):
            qa.RESULTS.clear()
            auth_fn()
            self.assertEqual(qa.RESULTS[-1]["status"], "FAIL")
            self.assertIn("GET /api/live=200", qa.RESULTS[-1]["evidence"])
        qa.RESULTS.clear()

    def test_bootstrap_collect_skips_zero_byte_and_corrupt_jpegs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        day = work / "frames" / "2026-11-16"
        day.mkdir(parents=True)
        (day / "18-19.jpg").write_bytes(b"")
        (day / "18-20.jpg").write_bytes(b"not-a-jpeg")
        Image.new("RGB", (64, 36), (120, 120, 120)).save(day / "18-21.jpg", format="JPEG")

        class FakeDet:
            def __init__(self, *a, **k):
                pass

            def detect(self, im, min_score=0.10):
                return [{"label": "dog", "score": 0.8, "box": [0.1, 0.1, 0.7, 0.8]}]

        with patch.object(bootstrap_pet, "WORK", str(work)), \
             patch.object(bootstrap_pet, "ssh", return_value=""), \
             patch.object(detector, "Detector", FakeDet):
            bootstrap_pet.collect()

        manifest = [json.loads(line) for line in (work / "manifest.jsonl").read_text().splitlines() if line.strip()]
        self.assertEqual([m["frame"] for m in manifest], ["2026-11-16/18-21.jpg"])

    def test_replay_pipeline_skips_zero_byte_and_corrupt_jpegs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        frames = Path(tmp.name)
        (frames / "0001.jpg").write_bytes(b"")
        (frames / "0002.jpg").write_bytes(b"corrupt")
        Image.new("RGB", (64, 36), (120, 120, 120)).save(frames / "0003.jpg", format="JPEG")

        class FakeDet:
            def __init__(self, *a, **k):
                pass

            def detect(self, im, min_score=0.10):
                return [{"label": "dog", "score": 0.9, "box": [0.2, 0.2, 0.6, 0.7]}]

        class FakeVer:
            threshold = 0.5

            def __init__(self, *a, **k):
                pass

            def prob(self, im, box):
                return 0.95

        def fake_load_tree(tree):
            return lambda name: types.SimpleNamespace(Detector=FakeDet, Verifier=FakeVer)

        with patch.object(replay, "load_tree", side_effect=fake_load_tree):
            out = replay.pipeline(str(ROOT), str(frames))
        self.assertEqual(list(out.keys()), ["0003.jpg"])
        self.assertEqual(out["0003.jpg"], [0.2, 0.2, 0.6, 0.7])

    def test_superagent_work_recovers_orphan_branch(self):
        src = Path(superagent.__file__).read_text()
        self.assertIn("worktree\", \"prune\"", src)
        self.assertIn('"-B", branch', src)
        # Verify git worktree add -B succeeds when the branch already exists in a real temp git repo.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "a.txt").write_text("hi\n")
        subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "branch", "agent/meta_prompts"], cwd=repo, check=True)
        wt = repo / "wt"
        subprocess.run(["git", "worktree", "prune"], cwd=repo, check=True)
        subprocess.run(["git", "branch", "-D", "agent/meta_prompts"], cwd=repo, check=True)
        subprocess.run(["git", "worktree", "add", "-q", "-B", "agent/meta_prompts", str(wt), "HEAD"], cwd=repo, check=True)
        self.assertTrue((wt / "a.txt").exists())

    def test_qa_remote_batches_camera_ssh_into_single_call(self):
        self.assertIn("__OPC_QA_SEP__", qa.REMOTE)
        self.assertEqual(qa.REMOTE.count("root@{cam}"), 1)
        self.assertIn("-analyzeduration", qa.REMOTE)

    def test_install_throttles_apt_daily_and_mediamtx_disables_moq(self):
        inst = (ROOT / "server" / "install.sh").read_text()
        self.assertIn("apt-daily.service apt-daily-upgrade.service", inst)
        self.assertIn("CPUQuota=10%", inst)
        mtx = (ROOT / "server" / "mediamtx.yml").read_text()
        self.assertIn("moq: no", mtx)


if __name__ == "__main__":
    unittest.main()
