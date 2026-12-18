"""A slow sign-in check or database call must not hold up other requests (the server runs one worker)."""

import asyncio
import os
import sys
import time
from pathlib import Path

os.environ.pop("VERCEL", None)
os.environ.update(HOSTED="", CLERK_PUBLISHABLE_KEY="", NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY="", DATABASE_URL="")

import httpx  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the backend modules sit one folder up
import docstore  # noqa: E402
import main  # noqa: E402
import users  # noqa: E402

real = users.authenticate


def slow(header):
    time.sleep(1)  # stands in for a database or Clerk that hangs
    return real(header)


users.authenticate = slow


async def run():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        start = time.perf_counter()
        held = asyncio.create_task(c.get("/api/profile"))
        await asyncio.sleep(0.1)
        assert (await c.get("/healthz")).json() == {"ok": True}
        assert time.perf_counter() - start < 0.5, "healthz waited for the slow request"
        assert (await held).status_code == 200  # the user set off the loop still reaches the handler


asyncio.run(run())

# a slow database read inside the routes: a plain def route and an async one that wraps its store calls
users.authenticate = real
real_load = docstore.load


def slow_load(*a):
    time.sleep(1)
    return real_load(*a)


docstore.load = slow_load


async def routes():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        start = time.perf_counter()
        held = [
            asyncio.create_task(c.get("/api/profile")),
            asyncio.create_task(c.post("/prepare/mcq/answer", json={"id": "none", "pick": 0})),
        ]
        await asyncio.sleep(0.1)
        assert (await c.get("/healthz")).json() == {"ok": True}
        assert time.perf_counter() - start < 0.5, "healthz waited for a slow store read"
        assert [(await t).status_code for t in held] == [200, 400]


asyncio.run(routes())
print("slow db check passed")
