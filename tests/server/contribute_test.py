"""Check what the optional agent would publish. No fetch, push, or real settings."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
os.environ["PETCAM_CONFIG"] = str(ROOT / "config/site.env.example")
sys.path.insert(0, str(ROOT / "tools"))
import contribute  # noqa: E402


def git(*args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def local_run(cmd, **kwargs):
    if cmd[:2] == ["git", "fetch"]:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    if cmd[0] == "gh" or cmd[:2] == ["git", "push"]:
        raise AssertionError("unexpected publication")
    kwargs.setdefault("cwd", repo)
    return run(cmd, **kwargs)


with tempfile.TemporaryDirectory() as tmp:
    repo = Path(tmp)
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    for folder in ("tools", "config", "eval"):
        (repo / folder).mkdir()
    shutil.copy(ROOT / "tools/check_public.sh", repo / "tools")
    (repo / "config/site.env").write_text("PUBLIC_HOST=device.example.invalid\n")
    (repo / "config/private_terms.txt").write_text("room fixture\n")
    (repo / "old").write_text("old")
    git("add", "old")
    git("commit", "-qm", "base")
    git("update-ref", "refs/contrib/upstream-main", "HEAD")
    (repo / "old").unlink()
    (repo / "new file").write_text("new")
    git("add", "old", "new file")
    git("commit", "-qm", "replace a file")
    args = dict(ident="report-20260101-120000", commit=git("rev-parse", "HEAD"), title="Fix delayed status",
                public_summary="Show a fresh status on wake.", evidence="before and after", tests="passed")
    run = contribute.run
    with patch.object(contribute, "ROOT", tmp), patch.object(contribute, "DRY", True), \
            patch.object(contribute, "plan", return_value={"go": True, "fork_owner": "example"}), \
            patch.object(contribute, "run", side_effect=local_run):
        for field, value in (("tests", "room fixture"), ("evidence", "device.example.invalid"),
                             ("title", "room fixture"), ("public_summary", "room fixture")):
            status, detail = contribute.contribute(**{**args, field: value})
            assert status == "skipped" and value not in detail, (field, status)
        status, detail = contribute.contribute(**args)
        assert status == "dry", status
        proposed = json.loads(detail)
        assert args["ident"] not in proposed["branch"]
        assert args["public_summary"] in proposed["body"]
        assert args["title"] == proposed["title"]
        (repo / "new file").write_text("room fixture")
        git("commit", "-qam", "private change", "--amend")
        status, detail = contribute.contribute(**{**args, "commit": git("rev-parse", "HEAD")})
        assert status == "skipped" and "refused the change" in detail, (status, detail)
print("contribution privacy ok")
