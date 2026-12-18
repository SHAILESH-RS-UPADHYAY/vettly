"""A public server (HOSTED=1) without Clerk keys refuses everyone instead of sharing the local profile."""

import os
import sys
from pathlib import Path

os.environ.pop("VERCEL", None)
# empty, not removed: backend/.env must not fill them back in
os.environ.update(HOSTED="True", CLERK_PUBLISHABLE_KEY="", NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY="", DATABASE_URL="")

from fastapi.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the backend modules sit one folder up
import config  # noqa: E402
import main  # noqa: E402
import users  # noqa: E402

with TestClient(main.app) as client:
    for path in ("/context", "/api/profile", "/api/chat/history"):
        assert client.get(path).status_code == 503, path
    assert client.get("/api/config").json() == {"auth": "unconfigured"}
    assert client.get("/healthz").json() == {"ok": True}

    # on your own machine (HOSTED unset) nothing changes
    config.HOSTED = False
    assert client.get("/api/config").json() == {"auth": "none"}
    assert users.authenticate("") == "local"

# sign-in without a database must not start: people would find empty accounts
config.HOSTED, config.CLERK_PUBLISHABLE_KEY = True, "pk_test_x"
try:
    with TestClient(main.app):
        raise AssertionError("started without DATABASE_URL")
except RuntimeError as e:
    assert "DATABASE_URL" in str(e), e

print("hosted guard check passed")
