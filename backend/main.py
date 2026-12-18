"""Vettly's FastAPI app: middleware, the feature routers, the app page and the static files of web/.

Run locally with `python main.py` from backend/. On the server, uvicorn runs `main:app` (deploy/ecosystem.config.cjs).
"""

import asyncio
import contextvars
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

import allowance
import config
import users
from routers import account, bento, context, copilot, history, mentor, prep

# Windows consoles default to cp1252, which can't print every name or answer in the logs
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s │ %(name)-20s │ %(levelname)-7s │ %(message)s", datefmt="%H:%M:%S"
)
logger = logging.getLogger("vettly")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if config.HOSTED and users.auth_enabled() and not config.DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set: accounts would be written to files on this server")
    for problem in config.validate_config():
        logger.warning(problem)
    storage = (
        ("Postgres" if config.DATABASE_URL else "local files") if users.auth_enabled() else "local files, single user"
    )
    # no address here: uvicorn picks the port and prints it itself
    logger.info(f"Vettly is up (AI: {config.get_active_llm_provider()}, data: {storage})")
    yield


app = FastAPI(
    title="Vettly", description="Interview prep and a live copilot for every field", version="1.0.0", lifespan=lifespan
)

# Cross-site callers are allowed only from ALLOWED_ORIGINS (any, when unset). Sign-in travels as a bearer token,
# never a cookie, so no credentials are ever shared cross-site.
_origins = [o.strip().rstrip("/") for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["authorization", "content-type"],
)
# Text goes out compressed (about 70% smaller on a phone). Streamed answers send "Content-Encoding: identity",
# which this layer leaves alone, so they still arrive word by word.
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def who_is_asking(request: Request, call_next):
    """Each request starts with nobody signed in; anything that reads or writes data needs a verified session."""
    users.begin_request()
    allowance.own_keys.set(None)
    allowance.own_custom.set(None)
    shared_left = None  # free answers left today, when this answer runs on Vettly's shared keys
    if request.method != "OPTIONS" and users.is_protected(request.url.path):

        def check():
            users.authenticate(request.headers.get("authorization", ""))
            return allowance.begin_ai_call() if allowance.is_ai(request.url.path, request.method) else None

        try:
            # token check and usage count hit the network and the database: run them off the event loop,
            # then bring back what they set (who is asking, their own keys) into this request
            ctx = contextvars.copy_context()
            shared_left = await asyncio.to_thread(ctx.run, check)
            for var, value in ctx.items():
                var.set(value)
        except users.AuthError as e:
            return JSONResponse(status_code=e.status, content={"detail": str(e)})
        except allowance.LimitReached as e:
            return JSONResponse(status_code=429, content={"detail": str(e)})
    response = await call_next(request)
    if shared_left is not None:  # the page counts these and now and then suggests the user's own free key
        response.headers["X-Vettly-Free-Left"] = str(shared_left)
    # browser hardening: no MIME sniffing, no framing by other sites, no full URLs leaked to other origins
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if users.is_protected(request.url.path):
        response.headers.setdefault("Cache-Control", "no-store")  # personal data never sits in shared caches
    return response


# Every API route is declared before the static mount below, which catches everything else
for module in (account, context, prep, bento, copilot, mentor, history):
    app.include_router(module.router)


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Is the process up? No database and no sign-in, so a monitor can call it often."""
    return {"ok": True}


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def app_page(request: Request):
    """index.html with %SITE_URL% filled in, so Reddit, LinkedIn and X previews get absolute links on any domain."""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost").split(",")[0].strip()
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    # only a plain host[:port] and http(s) ever reach the page: a forged header can't break out of the meta tags
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}(:\d{1,5})?", host):
        host = "localhost"
    if proto not in ("http", "https"):
        proto = "https"
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8").replace("%SITE_URL%", f"{proto}://{host}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


if __name__ == "__main__":
    import threading
    import webbrowser

    import uvicorn

    if os.getenv("AUTO_OPEN_BROWSER", "1") == "1":
        threading.Timer(1.5, lambda: webbrowser.open(f"http://{config.HOST}:{config.PORT}")).start()
    # the reloader is opt-in: it can leave a stale worker holding the port
    uvicorn.run("main:app", host=config.HOST, port=config.PORT, reload=os.getenv("RELOAD") == "1", log_level="info")
