#!/usr/bin/env bash
# Updates Vettly on the server: pull, install, reload. Safe to run again.
set -euo pipefail
cd "$(dirname "$0")/.."

git pull --ff-only origin main
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install --quiet -r requirements.txt
pm2 startOrReload deploy/ecosystem.config.cjs
