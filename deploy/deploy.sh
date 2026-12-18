#!/usr/bin/env bash
# Updates Vettly on the server. Safe to run again.
# The new packages go in first: if that fails, the running site keeps its old pages and old code together.
set -euo pipefail
cd "$(dirname "$0")/.."

git fetch --quiet origin main
[ -x .venv/bin/python ] || python3 -m venv .venv
git show FETCH_HEAD:requirements.txt | .venv/bin/python -m pip install --quiet -r /dev/stdin
git merge --ff-only FETCH_HEAD
pm2 startOrReload deploy/ecosystem.config.cjs
