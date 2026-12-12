# Working on OpenPetCam

A public repo for a private camera. Work offline by default. A Git checkout can exercise
the real state machines without a camera, server, downloaded models or private settings.

**OpenPetCam automation only.** Keep the assigned role, tool limits and output schema.
The router only routes. Workers (`PETCAM_AGENT_WORKER=1`) propose changes in their worktree
and run focused checks through Python. Never stage, commit, push, deploy, modify remote state,
weaken checks or inspect judge data as a worker. Only a meta task may edit `agent/prompts/`,
and then only those templates. The harness handles shipping and replies.

## Start and verify

Use Python 3.12 and Node.js. [Contributor setup](CONTRIBUTING.md) covers the other tools and Git hooks.
For a new development checkout, create the virtual environment once and reuse it.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
tools/run_tests.sh --smoke
```

- Check `git status --short` and preserve other work. For a multi-part change,
  identify the behavior, constraints and how to prove the result before editing.
- Reproduce a bug with a failing synthetic case first. Run one or more scripts with
  `python3 tools/run_tests.py tests/server/presence_test.py`. Use `tools/run_tests.sh --list`
  to find others. Many tests have top-level assertions that test discovery misses.
- For review, run `tools/run_tests.sh` (lint, shell syntax and the full offline suite)
  and `tools/check_public.sh --worktree` (includes new files). Review the diff and untracked
  files. Report the result, commands, skips and what still needs a live check. A smoke run
  alone covers only a sample.

## Where to start

| Change | Code and focused checks |
| --- | --- |
| Live view or phone UI | `server/index.html`, `server/app.py`, `server/themes.css`. Run `tests/server/js_syntax_test.py` and the relevant UI or video script. Check visible states at phone width with synthetic data. |
| Presence, Find or Follow | `server/watch.py`, `server/tracker.py`, `server/detector.py`. Under `tests/server/` start with `presence_test.py`, `tracker_test.py` or `follow_test.py`. |
| Camera, audio or privacy | Read [camera quirks](docs/camera-thingino.md) and [privacy](docs/privacy.md) first. Run `tools/run_tests.sh tests/server/privacy*_test.py`. |
| Simulator and calibration | `sim/` and `tests/sim/`. Use synthetic rooms and fixed seeds. Keep real captures and learned policies private. |
| Reports and automation | [Report triage](.agents/skills/openpetcam-triage/SKILL.md), [agent design](docs/superagent.md), `tools/report_agent.py`, `tools/superagent.py` and `tests/server/agent*_test.py`. |
| Installation or updates | [Architecture](docs/architecture.md), [updates](docs/updates.md). Register new server modules and served assets in `server/install.sh`. Run `tests/server/install_files_test.py` and `tests/server/update_test.py`. |
| Public website | `site/` is separate from the camera UI. Preview with `python3 -m http.server 8000 --bind 127.0.0.1 --directory site`. Changes on main can publish to Pages. |

## Constraints that affect the design

- Keep names, addresses, reports, media, labels, room data and local paths out of Git, issues
  and public summaries. Use `config/site.env.example` in tests. Never print secrets, request
  passwords in chat or bypass the hooks. Inspect binary assets manually.
- Privacy pause stops picture and microphone. Keep access blocked on failed confirmation.
  Respect [owner steering](agent/steer.md) on sound and motor noise. Never start a second camera push.
- The reference server has 512 MB RAM and limited CPU credits. Train and evaluate locally.
  Measure new background work against [the existing budget](docs/performance.md).
  Give unattended jobs a heartbeat checked by `server/alert.py`.
- Fit thresholds to independent labels, split by day and compare with the free baseline
  ([evaluation](docs/evaluation.md)). A detector's output cannot validate itself.
- Only push, publish or deploy when the owner asks. Use live access only within the task.
  `./setup`, `./deploy.sh`, `tools/status.sh` and `tools/qa.py` contact a real install.
  Keep `tests/onserver/` out of local discovery.
  [Live checks and releases](CONTRIBUTING.md#live-checks-and-releases) explain side effects.
