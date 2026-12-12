# Contributing to OpenPetCam

You can work on detection, camera controls and the phone UI using simulated inputs on a laptop.
[AGENTS.md](AGENTS.md) maps common tasks to source files and focused checks. Claude Code imports
the same instructions from [CLAUDE.md](CLAUDE.md).

## Offline setup

Use a Git clone on a development machine. Some tests consult Git and some imports prefer
`/opt/petcam` over the checkout. Leave the installed server to the live checks below.

- Use Python 3.12, Bash, Git, Node.js, a C/C++ toolchain and FFmpeg with `ffprobe`.
  The Linux native audio fixtures run on Linux. Missing codec tools can skip media coverage.
- For a new clone, run the commands below. If you use a custom Git hooks directory, integrate
  the two hooks from `.githooks/` there instead of replacing it.

```sh
git clone https://github.com/crimeacs/OpenPetCam.git
cd OpenPetCam
git config core.hooksPath .githooks
python3.12 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
tools/run_tests.sh --smoke
```

In a new shell, reactivate the environment with `. .venv/bin/activate`.
`./setup` provisions a real installation. Offline tests set both `PETCAM_SITE_ENV` (server)
and `PETCAM_CONFIG` (laptop tools) to the public example automatically.

## Test a change

| Goal | From the repo root |
| --- | --- |
| Find offline scripts | `tools/run_tests.sh --list` |
| Get quick feedback across subsystems | `tools/run_tests.sh --smoke` |
| Test one change | `tools/run_tests.sh tests/server/presence_test.py` |
| Check a whole feature | `tools/run_tests.sh tests/server/video*_test.py` |
| Exercise simulator code | `tools/run_tests.sh tests/sim/search_routes_test.py` |
| Run the checks used by CI and releases | `tools/check_public.sh --all && tools/run_tests.sh` |
| Include new files in the privacy review | `tools/check_public.sh --worktree` |

The shell entry point calls `python3 tools/run_tests.py` with the same arguments.
The full run checks Python with Pyflakes, parses shell scripts and runs each offline script in
its own process. A focused run skips lint. For full output from a failing or skipped suite,
rerun its printed path. Avoid `python -O` and `PYTHONOPTIMIZE` because many tests use plain assertions.

**Adding a test** · Put self-contained `*_test.py` files directly under `tests/server/` or
`tests/sim/`. The runner picks them up automatically. Use temporary directories, simulated
time, in-memory databases and fake hardware. [Presence](tests/server/presence_test.py) drives
real watcher logic and [report evidence](tests/server/report_evidence_test.py) exercises a local
HTTP server. The firmware installer has a separate [fake root](tools/firmware/prudynt-timestamps/install_helper_test.py).
The PPO parity script needs trained artifacts and is excluded. Keep new live checks in
[tests/onserver/](tests/onserver/README.md).

## Prepare a pull request

- For a bug, show the regression failing on the original behavior and passing after the change.
  Include a nearby case that should stay unchanged. For performance work, compare the same workload
  before and after. For UI work, check the affected state with synthetic data at phone width.
- Run the full offline checks when possible. Name any omitted tests or skipped platforms in
  [the pull request](.github/pull_request_template.md). For a motor or audio change, describe
  noise, frequency, limits and the effect on privacy.
- Run `tools/check_public.sh --worktree` and review `git status --short`, the diff and new files.
  The pre-commit hook checks what is staged. The commit-message hook checks the message.
  Neither can tell what a binary photograph or recording depicts.
- Keep install settings in ignored `config/site.env`, home-specific terms in
  `config/private_terms.txt` and case files in `eval/`. Leave names, addresses, media, labels,
  reports and private logs out of Git and public discussions. See [privacy](docs/privacy.md).

The optional [self-improvement system](docs/superagent.md) can offer verified fixes upstream
through `tools/contribute.py`. Set `CONTRIBUTE=off` in `config/site.env` to keep them local.

## Live checks and releases

Only use these workflows for a task that calls for them. Offline changes can be reviewed without
access to an installation.

- **Inspect an install.** `tools/status.sh` reads service health, watcher freshness, memory and
  CPU over SSH. `python3 tools/qa.py` checks the live system. Its `--hardware` option moves
  the camera and toggles night vision. Some [on-server checks](tests/onserver/README.md)
  change privacy state. Even `tools/report_agent.py --dry-run` can contact the server and run a worker.
- **Deploy to one installation.** See [installation](docs/install.md). `./deploy.sh` syncs
  the local `server/`, models and site settings, deletes stale files in the remote staging
  tree and restarts services. Check which local changes and trained verifier would ship.
  Keep the downgrade guard. After a requested deploy, verify service health, watcher progress,
  the loaded verifier and the original symptom. For encoder changes, check MediaMTX logs too.
- **Publish a release.** A pushed `vX.Y.Z` tag with a matching `## [X.Y.Z]` section in
  `CHANGELOG.md` triggers [release.yml](.github/workflows/release.yml).
  [Automatic updates](docs/updates.md) distribute the server archive to eligible installs.
