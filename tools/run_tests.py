"""Run the offline gate or specific test scripts in their own Python processes."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = Path("tools/firmware/prudynt-timestamps/install_helper_test.py")
# The trained policy and its source checkpoint belong to a particular installation.
PRIVATE = Path("tests/sim/ppo_server_parity_test.py")
SMOKE = [Path(f"tests/server/{name}_test.py") for name in (
    "tracker", "presence", "app_batch", "privacy_watch", "js_syntax", "agent_poll", "install_files",
)] + [Path("tests/sim/world_test.py")]


def offline_tests():
    # Many scripts execute assertions at module level. Import-based discovery misses these.
    scripts = [p for suite in ("server", "sim") for p in sorted(Path("tests", suite).glob("*_test.py"))
               if p != PRIVATE]
    return [p for p in scripts + [INSTALLER] if p.is_file() and p.resolve() == ROOT / p]


def timeout_seconds(path):
    if path.name == "sim_test.py":
        return 600
    if path.parent == Path("tests/server") or path.name in ("sysid_recovery_test.py", "ab_report_test.py"):
        return 300
    return 120


def lint():
    print("== pyflakes and shell syntax", flush=True)
    subprocess.run([sys.executable, "-m", "pyflakes", "server", "tools", "tests", "sim", "setup"], check=True)
    scripts = [Path("deploy.sh"), *Path("server").glob("*.sh"), *Path("tools").rglob("*.sh"),
               Path(".githooks/pre-commit"), Path(".githooks/commit-msg")]
    for path in scripts:
        subprocess.run(["bash", "-n", path], check=True)


def main():
    os.chdir(ROOT)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print selected paths without running checks")
    parser.add_argument("--smoke", action="store_true", help="run a short cross-section of the offline suite")
    parser.add_argument("paths", nargs="*", type=Path, help="repo-relative test files (default: lint and all offline scripts)")
    args = parser.parse_args()
    if args.smoke and args.paths:
        parser.error("choose either --smoke or test paths")
    available = offline_tests()
    full = not args.paths and not args.smoke
    tests = SMOKE if args.smoke else args.paths or available
    if full and not args.list and not set(SMOKE + [INSTALLER]).issubset(available):
        parser.error("incomplete offline suite. Check the smoke and firmware installer scripts")
    for path in tests:
        if path not in available:
            parser.error(f"{path} is not an offline test. See --list")
    if args.list:
        print(*tests, sep="\n")
        return
    if not __debug__:
        parser.error("tests require assertions. Unset PYTHONOPTIMIZE and omit -O")
    if any(Path("/opt/petcam").glob("*.py")):
        parser.error("installed /opt/petcam modules can shadow this checkout. Use a development machine")
    os.environ.update(PETCAM_SITE_ENV="config/site.env.example", PETCAM_CONFIG="config/site.env.example")
    if not args.paths and not shutil.which("node"):
        parser.error("Node.js is required for the offline UI checks")
    if full:
        if not (shutil.which("clang++") or shutil.which("c++")):
            parser.error("3D acoustic physics checks require a C++ compiler")
        lint()

    skipped = []
    for i, path in enumerate(tests, 1):
        print(f"== [{i}/{len(tests)}] {path}", flush=True)
        try:
            result = subprocess.run([sys.executable, path], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace", timeout=timeout_seconds(path))
            if result.returncode or args.paths or os.environ.get("CI"):
                print(result.stdout, end="", flush=True)
            result.check_returncode()
            for line in result.stdout.splitlines():
                if "skipped=" in line or "skipped:" in line or "skipped (" in line:
                    skipped.append(f"{path}  {line}")
        except subprocess.TimeoutExpired as error:
            if error.stdout:
                print(error.stdout.decode(errors="replace"), flush=True)
            sys.exit(f"{path} timed out after {timeout_seconds(path)} seconds")
    print(f"{len(tests)} offline scripts completed")
    if skipped:
        print("Reported skips", *skipped, sep="\n")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(str(error))
