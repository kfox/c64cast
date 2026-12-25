#!/usr/bin/env bash
# Pre-commit gate: run the unittest suite. Invoked by .pre-commit-config.yaml.
set -euo pipefail

cd "$(dirname "$0")/.."
# PYTHONPATH=tests arms the filesystem sandbox (tests/sitecustomize.py), in
# unittest_parallel's worker processes as well as in the parent.
PYTHONPATH=tests python -m unittest_parallel -s tests
