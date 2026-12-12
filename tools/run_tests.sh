#!/usr/bin/env bash
# Keep the same entry point for contributors, CI and releases.
set -eu
exec python3 "$(dirname "$0")/run_tests.py" "$@"
