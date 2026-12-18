#!/usr/bin/env bash
# Updates Vettly on the server: pull, install, restart, health check. Safe to run again.
# GitHub Actions runs it after every push to main (.github/workflows/deploy.yml); you can run it by hand too.
set -euo pipefail
cd "$(dirname "$0")/.."

git pull --ff-only origin main # never reset: a local change on the server stops the deploy instead of vanishing
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install --quiet -r requirements.txt
pm2 restart vettly

for i in 1 2 3 4 5 6; do
  if curl -fsS --max-time 5 http://127.0.0.1:8001/healthz >/dev/null; then
    echo "vettly is up ($(git log --oneline -1))"
    exit 0
  fi
  sleep 5
done
echo "vettly did not answer /healthz after restart; check: pm2 logs vettly --lines 50" >&2
exit 1
