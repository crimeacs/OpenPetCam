#!/usr/bin/env bash
# No arguments checks staged blobs, including partially staged changes.
# --all checks tracked files on disk. --worktree includes non-ignored untracked files too.
# --files PATH... checks named files. --message PATH checks a proposed commit message.
# Install both hooks with git config core.hooksPath .githooks
set -eu
exec python3 - "$@" <<'PY'
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def paths(*args):
    return [os.fsdecode(p) for p in git(*args, "-z").split(b"\0") if p]


def private_patterns():
    # Linked worktrees typically have no local settings. Look up each file independently.
    main = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n"))).parent

    def lines(name):
        path = Path("config", name)
        if not path.exists():
            path = main / path
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    settings = lines("site.env")
    if not settings:
        print("check_public: no site settings available for install-specific checks", file=sys.stderr)
    patterns = [r"BEGIN [A-Z ]*PRIVATE KEY", r"AKIA[0-9A-Z]{16}", r"pbkdf2_sha256\$[0-9]+\$[0-9a-f]{16}",
                r"sk-[A-Za-z0-9]{20,}", re.escape(str(Path.home()) + "/")]
    for line in settings:
        key, _, value = line.partition("=")
        key = key.strip()
        # Match the inline comments in config/site.env.example without sourcing private settings.
        value = re.split(r"\s+#", value, maxsplit=1)[0].strip().strip("\"'")
        if key == "PET_NAME" and len(value) > 2:
            patterns.append(r"(?<!\w)(?i:" + re.escape(value) + r")(?!\w)")
        if key in ("PUBLIC_IP", "PUBLIC_HOST", "SSH_HOST", "CAMERA_LAN_IP", "CAMERA_WG_PUBKEY"):
            host = value.partition("@")[2] if "@" in value else value
            if host:
                patterns.append(re.escape(host))
    for line in lines("private_terms.txt"):
        term = line.partition("#")[0].strip()
        if len(term) > 2:
            patterns.append("(?i:" + re.escape(term) + ")")
    return re.compile("|".join(patterns))


def read_file(path):
    # Scan the link target string that Git would store, never the file it points to.
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return os.fsencode(os.readlink(path))
    if not stat.S_ISREG(mode):
        raise ValueError("unsupported file type")
    return path.read_bytes()


def check(args):
    message = len(args) == 2 and args[0] == "--message"
    if message:
        message_file = Path(args[1]).absolute()
    os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    if not args:
        # --no-renames presents a rename as deletion + addition, so the destination is checked.
        files = paths("diff", "--cached", "--no-renames", "--name-only", "--diff-filter=d")
    elif args in (["--all"], ["--worktree"]):
        extra = ["--others", "--exclude-standard"] if args == ["--worktree"] else []
        deleted = set(paths("ls-files", "--deleted"))
        files = [f for f in paths("ls-files", "--cached", *extra) if f not in deleted]
    elif args[0] == "--files" and len(args) > 1:
        files = [os.path.relpath(f) for f in args[1:]]
    elif message:
        files = ["commit message"]
    else:
        raise ValueError("invalid arguments")

    private = private_patterns()
    media = (".json", ".npz", ".npy", ".f32", ".u8", ".jpg", ".png", ".pcm", ".wav", ".glb", ".blend")
    for name in files:
        if (name.startswith(("../", "eval/", "models/")) or name == "agent/lessons.md"
                or (name.startswith("config/") and name != "config/site.env.example")
                or (name.startswith("sim/world/") and name.lower().endswith(media))):
            sys.exit("check_public: refusing a private data path")
        if private.search(name):
            sys.exit("check_public: refusing a filename containing private information")
        if not args:
            data = git("cat-file", "blob", ":0:" + name)
        else:
            data = read_file(message_file if message else Path(name))
        # Match grep -I for binary assets. Never print the match, secret, or surrounding text.
        if (message or b"\0" not in data[:8192]) and private.search(data.decode("utf-8", "replace")):
            sys.exit(f"check_public: remove private information from {name!r}")


try:
    check(sys.argv[1:])
except (OSError, ValueError, subprocess.CalledProcessError):
    sys.exit("check_public: could not read the requested files or configuration")
PY
