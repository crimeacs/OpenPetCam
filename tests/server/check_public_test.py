"""Exercise the public-repo guard in a throwaway clone and linked worktree, without real settings."""
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "core.hooksPath=.githooks", *args], cwd=cwd, check=True, capture_output=True)


def check(*args, refused=False, command="tools/check_public.sh"):
    r = subprocess.run(["bash", command, *args], cwd=wt, capture_output=True, text=True)
    assert r.returncode == int(refused), (args, r.returncode, r.stdout, r.stderr)
    for value in ("Biscuitzz", "blue sofa corner", "sample.invalid", "private line", key):
        assert value.lower() not in (r.stdout + r.stderr).lower(), "guard echoed private evidence"


key = "AKIA" + "B" * 16
with tempfile.TemporaryDirectory() as d:
    main = Path(d) / "main"
    for script in ("tools/check_public.sh", ".githooks/commit-msg"):
        (main / script).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / script, main / script)
    (main / "config").mkdir()
    (main / ".gitignore").write_text("config/\neval/\n")
    (main / "config/site.env").write_text(' PET_NAME = "Biscuitzz"\nSSH_HOST=remote@sample.invalid\n'
                                          'PUBLIC_HOST=cam.example.invalid  # hostname\n')
    (main / "config/private_terms.txt").write_text("blue sofa corner # a label")
    (main / "tracked file").write_text("clean")
    git(main, "init", "-q")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "init")
    wt = Path(d) / "work tree"
    git(main, "worktree", "add", "-q", "-b", "linked", str(wt))
    assert not (wt / "config/site.env").exists()

    name = "a file.js"
    for text in ("// Mark BISCUITZZ here", "she sleeps in the Blue Sofa Corner", "sample.invalid",
                 "cam.example.invalid", key):
        (wt / name).write_text("private line " + text)
        check("--files", name, refused=True)
    check("--all")  # Untracked edits are only included on request.
    check("--worktree", refused=True)
    (wt / name).write_text("sampleXinvalid Biscuitzzes")
    check("--files", name)
    check("--worktree")
    (wt / "tracked file").unlink()
    check("--worktree")
    git(wt, "add", "-A")
    check()

    # Check the index even when the working copy hides the private staged version, and vice versa.
    (wt / name).write_text("private line " + key)
    git(wt, "add", name)
    (wt / name).write_text("clean")
    check(refused=True)
    check("--worktree")
    git(wt, "add", name)
    (wt / name).write_text("Biscuitzz")
    check()
    check("--all", refused=True)
    (wt / name).write_text("clean")

    for path in ("eval/capture.jpg", "sim/world/private room.npz", "models/verifier.json", "config/private.env"):
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_bytes(b"\0")
        check("--files", path, refused=True)
        (wt / path).unlink()
    check("--files", "missing file", refused=True)
    (wt / "eval/capture.jpg").write_bytes(b"\0")
    check("--worktree")  # ignored private data is not scanned

    hook = ".githooks/commit-msg"
    msg = wt / "commit message"
    msg.write_text("private line Biscuitzz")
    check(msg, command=hook, refused=True)
    msg.write_text("private line blue sofa corner")
    check(msg.name, command=hook, refused=True)
    msg.write_text("Fix alert when camera is offline")
    check(msg, command=hook)

    (main / "config/site.env").unlink()
    (wt / name).write_text("blue sofa corner")
    check("--worktree", refused=True)
    (wt / name).write_text("clean")
    git(wt, "mv", name, "blue sofa corner.js")
    check(refused=True)

print("check_public ok")
