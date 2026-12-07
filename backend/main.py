"""
Vettly — Main FastAPI Server
"""

import json
import os
import logging
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

# Prevent Windows cp1252 UnicodeEncodeError on console prints/logs
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Optional

import config
import allowance
import docstore
import users
from users import PerUser
from ai.context_engine import ContextEngine
from ai.humanizer import Humanizer
from ai.qa_generator import QAGenerator
from ai.answer_validator import AnswerValidator
from context.resume_parser import ResumeParser
from context.github_scraper import GitHubScraper
from context.qa_cache import QACache

# ─── Logging ──────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(name)-20s │ %(levelname)-7s │ %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vettly")


# ─── Global State ─────────────────────────────────────────────
# Stores that hold someone's data are PerUser: each request sees only the signed-in user's own copy
context_engine = PerUser(ContextEngine)
resume_parser = ResumeParser()
github_scraper = GitHubScraper()
qa_generator = QAGenerator()
answer_validator = AnswerValidator()
qa_cache = PerUser(QACache)


def profile_context() -> str:
    """The candidate's onboarding answers as a short context block, so Prep and Copilot work with no resume at all."""
    prof = profile_store.get()
    rows = [(k, (prof.get(k) or "").strip()) for k in ("name", "field", "role", "level")]
    rows = [f"{k.title()}: {v}" for k, v in rows if v]
    if prof.get("subjects"):
        rows.append("Subjects they are practising: " + ", ".join(prof["subjects"]))
    if len(prof.get("roles") or []) > 1:   # several target roles: say so, so questions spread across them
        rows = [r if not r.startswith("Role: ") else f"Target roles (prepare for any of these): {'; '.join(prof['roles'])}" for r in rows]
    return ("=== CANDIDATE PROFILE ===\n" + "\n".join(rows) + "\n(No resume uploaded: keep examples general and true to this field and level, never invent employers or projects.)") if rows else ""


def candidate_context(mode: str = "all") -> str:
    """Everything the AI may know about the candidate: their profile, then resume, notes, GitHub and the rest."""
    base = context_engine.get_full_context(mode)
    prof = profile_context()
    if not prof:
        return base
    return prof + ("\n\n" + base if context_engine.has_context() else "")


def has_any_context() -> bool:
    """A resume, notes or a JD, or at least the field and role from onboarding."""
    prof = profile_store.get()
    return context_engine.has_context() or bool(prof.get("field") or prof.get("role"))


def who() -> str:
    """The candidate's own name and role for prompts, from their profile (set at onboarding)."""
    prof = profile_store.get()
    name = prof.get("name") or "the candidate in YOUR BACKGROUND"
    return f"{name}, {prof['role']}" if prof.get("role") else name


# New stores for dashboard features
from stores import HistoryStore, AboutMeStore, ChatHistoryStore, RecycleBinStore, ProfileStore
profile_store = PerUser(ProfileStore)
history_store = PerUser(HistoryStore)
about_me_store = PerUser(AboutMeStore)
chat_store = PerUser(ChatHistoryStore)
recycle_bin_store = PerUser(RecycleBinStore)

# ─── App Lifecycle ────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    # Startup
    errors = config.validate_config()
    if errors:
        for err in errors:
            logger.warning(f"⚠️  {err}")
        logger.warning("Some features may not work without valid API keys.")
    else:
        logger.info("✅ All API keys validated")

    provider_name = config.get_active_llm_provider().upper()
    studio_url = f"http://{config.HOST}:{config.PORT}"
    if users.auth_enabled():
        logger.info(f"🔐 Sign-in on (Clerk), data in {'Postgres' if config.DATABASE_URL else 'local files'}")
    else:
        logger.info(f"📦 Q&A cache: {qa_cache.count} prepared answers (single-user local mode)")
    logger.info(f"🚀 Vettly Studio ready at: {studio_url} (Engine: {provider_name})")
    print(
        f"\n  ┌──────────────────────────────────────────────────────────────┐\n"
        f"  │  ❖ VETTLY — AI CAREER ARCHITECT & PREP STUDIO                │\n"
        f"  ├──────────────────────────────────────────────────────────────┤\n"
        f"  │  🌐 Studio Dashboard : {studio_url:<38}│\n"
        f"  │  🔌 Health Telemetry : {studio_url + '/api/health':<38}│\n"
        f"  │  🧠 Active AI Engine : {provider_name:<38}│\n"
        f"  └──────────────────────────────────────────────────────────────┘\n",
        flush=True,
    )

    yield

    # Shutdown
    logger.info("👋 Vettly server shutting down")


# ─── FastAPI App ──────────────────────────────────────────────
app = FastAPI(
    title="Vettly",
    description="AI-Powered Career Architect & Technical Prep Studio",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS: the web app is served from the same origin, so cross-site callers are only allowed from ALLOWED_ORIGINS.
# Sign-in travels as a bearer token, never a cookie, so no credentials are ever shared cross-site.
_origins = [o.strip().rstrip("/") for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["authorization", "content-type"],
)
# Text goes out compressed (about 70% smaller on a phone). Live-streamed answers (text/event-stream) are left alone,
# so they still arrive word by word.
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402
app.add_middleware(GZipMiddleware, minimum_size=1024)

# ─── Who is asking ───────────────────────────────────────────
@app.middleware("http")
async def who_is_asking(request: Request, call_next):
    """Each request starts with nobody signed in; anything that reads or writes data needs a verified session."""
    users.begin_request()
    allowance.own_keys.set(None)
    allowance.own_custom.set(None)
    shared_left = None   # free answers left today, when this answer runs on Vettly's shared keys
    if request.method != "OPTIONS" and users.is_protected(request.url.path):
        try:
            users.authenticate(request.headers.get("authorization", ""))
            if allowance.is_ai(request.url.path, request.method):
                shared_left = allowance.begin_ai_call()
        except users.AuthError as e:
            return JSONResponse(status_code=e.status, content={"detail": str(e)})
        except allowance.LimitReached as e:
            return JSONResponse(status_code=429, content={"detail": str(e)})
    response = await call_next(request)
    if shared_left is not None:   # the page counts these and now and then suggests the user's own free key
        response.headers["X-Vettly-Free-Left"] = str(shared_left)
    # browser hardening: no MIME sniffing, no framing by other sites, no full URLs leaked to other origins
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if users.is_protected(request.url.path):
        response.headers.setdefault("Cache-Control", "no-store")   # personal data never sits in shared caches
    return response


# ─── Static Files (Web Dashboard) ────────────────────────────
web_dir = Path(__file__).resolve().parent.parent / "web"

# ─── REST Endpoints ──────────────────────────────────────────

@app.get("/api/health")
async def root():
    """Health check."""
    return {
        "status": "running",
        "name": "Vettly",
        "version": "1.0.0",
        "provider": config.get_active_llm_provider(),
        "context_loaded": users.has_user() and context_engine.has_context(),
    }


@app.get("/api/config")
async def client_config():
    """What the web app needs before anyone signs in: whether sign-in is on, and Clerk's public key."""
    if not users.auth_enabled():
        return {"auth": "unconfigured" if config.ON_VERCEL else "none"}
    return {
        "auth": "clerk",
        "clerk_publishable_key": config.CLERK_PUBLISHABLE_KEY,
        "clerk_frontend_api": users.frontend_api(),
    }


@app.get("/api/profile")
async def get_profile():
    """The user's name, field, target role and level (empty until onboarding)."""
    return profile_store.get()


@app.post("/api/profile")
async def save_profile(request: Request):
    """Save onboarding answers; prompts, prep categories and daily concepts follow them."""
    return profile_store.update(await request.json())


@app.post("/api/subjects")
async def save_subjects(request: Request):
    """Subjects to practise (Agent Toolbelt): Prep Studio can aim a question or MCQs at one, Brain Bento follows them."""
    return {"subjects": profile_store.set_subjects((await request.json()).get("subjects"))}


@app.get("/api/subjects/suggest")
async def suggest_subjects():
    """The role kit: subjects that interviews for this user's field and role really test today, written by the AI
    once per field + role and kept on the profile. Someone with no subjects yet gets the first five added for them
    (once per role; they can remove any), so Prep Studio's subject picker and filters and Brain Bento fit the role
    from the start. No AI key or no answers left: nothing is suggested and nothing is spent."""
    prof = profile_store.get()
    field, role = (prof.get("field") or "").strip(), (prof.get("role") or "").strip()
    if not field and not role:
        return {"suggested": [], "subjects": prof.get("subjects") or []}
    key = f"{field}|{role}|{prof.get('level') or ''}".lower()
    kit = prof.get("kit") or {}
    if kit.get("for") != key:
        from ai.utils import generate_multi_provider_completion
        try:
            allowance.begin_ai_call()
            raw = await generate_multi_provider_completion(
                system_prompt=(
                    "You advise job candidates on what interviews test today. Return ONLY JSON: "
                    '{"subjects": [{"name": "1-3 words", "why": "one short line: how interviews for this role use it"}]} '
                    "with exactly 10 subjects for the given field, target role and level. Order them by how often they come up. "
                    "Cover the role's core craft AND the tools and tech now expected around it, even from outside the field "
                    "(for example an MBA aiming at product management is asked about SQL, product metrics, A/B testing, "
                    "Excel, basic Python and AI tools). Names are short, concrete and distinct: no sentences, no duplicates."
                ),
                user_prompt=f"Field: {field or 'not given'}\nTarget role: {role or 'any role in this field'}\nLevel: {prof.get('level') or 'any'}",
                max_tokens=900, temperature=0.4, json_mode=True, fast=True,
            )
            items = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["subjects"]
        except Exception as e:   # no key, no answers left, or a bad reply: the page keeps its plain suggestions
            logger.warning(f"Role kit unavailable: {e}")
            return {"suggested": [], "subjects": prof.get("subjects") or []}
        seen, clean = set(), []
        for s in items if isinstance(items, list) else []:
            name = " ".join(str(s.get("name", "")).split())[:40] if isinstance(s, dict) else ""
            if name and name.lower() not in seen:
                seen.add(name.lower())
                clean.append({"name": name, "why": " ".join(str(s.get("why", "")).split())[:140]})
        if not clean:
            return {"suggested": [], "subjects": prof.get("subjects") or []}
        kit = {"for": key, "subjects": clean[:10]}
        prof["kit"] = kit
        seeded = False
        if not prof.get("subjects") and prof.get("kit_seeded") != key:
            prof["kit_seeded"] = key
            profile_store.set_subjects([s["name"] for s in kit["subjects"][:5]])   # saves the profile too
            seeded = True
        else:
            docstore.save(users.user_id(), "profile", prof)
        return {"suggested": kit["subjects"], "subjects": prof.get("subjects") or [], "seeded": seeded, "role": role or field}
    return {"suggested": kit.get("subjects", []), "subjects": prof.get("subjects") or [], "seeded": False, "role": role or field}


@app.post("/api/prefs")
async def save_prefs(request: Request):
    """Per-account preferences, such as hidden optional tabs."""
    return {"prefs": profile_store.set_prefs(await request.json())}


TECH_FIELDS = ("", "technology", "software", "it", "engineering")


@app.get("/prepare/categories")
async def prep_categories():
    """Prep Studio's category tiles for this user's field: None keeps the curated tech set, otherwise eight
    AI-written categories for their field and role, cached in the profile until either changes."""
    prof = profile_store.get()
    field, role = (prof.get("field") or "").strip(), (prof.get("role") or "").strip()
    if field.lower() in TECH_FIELDS:
        return {"categories": None}
    key = f"{field}|{role}".lower()
    cached = prof.get("categories")
    if cached and prof.get("categories_for") == key:
        return {"categories": cached}
    from ai.utils import generate_multi_provider_completion
    import re
    try:
        allowance.begin_ai_call()
        raw = await generate_multi_provider_completion(
            system_prompt=(
                "You design interview practice categories. Return ONLY a JSON object: "
                '{"categories": [{"id": "UPPER_SNAKE_ID", "label": "Two or three words"}]} with exactly 8 categories '
                "that real interviewers use for this field and role. The first must be GENERAL (label: All-in-One) "
                "and include BEHAVIORAL and HR_CULTURE_FIT. Use the field's own words."
            ),
            user_prompt=f"Field: {field}\nTarget role: {role or 'any role in this field'}\nLevel: {prof.get('level') or 'any'}",
            max_tokens=600, temperature=0.4, json_mode=True, fast=True,
        )
    except Exception as e:   # no AI key yet, or the provider is down: keep the standard tiles
        logger.warning(f"Field categories unavailable: {e}")
        return {"categories": None}
    try:
        items = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["categories"]
        cats = []
        for c in items:
            cid = re.sub(r"[^A-Z0-9_]", "_", str(c.get("id", "")).upper())[:40].strip("_")
            if re.fullmatch(r"[A-Z][A-Z0-9_]{1,39}", cid) and cid not in [x["id"] for x in cats]:
                cats.append({"id": cid, "label": str(c.get("label", cid.title()))[:32]})
        cats = cats[:9]
    except Exception:
        return {"categories": None}
    profile_store.get().update({"categories": cats, "categories_for": key})
    docstore.save(users.user_id(), "profile", profile_store.get())
    return {"categories": cats}


@app.get("/api/bento/field")
async def bento_for_field(peek: bool = False, again: bool = False):
    """Brain Bento's "Fresh today": six concepts written for the user's own field and role, cached for the day. The
    built-in packs (web/bento-fields.js) need no AI; these are extra. `peek` returns today's six only if they were
    already written, so opening Brain Bento never spends an answer: the user asks for them with a button."""
    prof = profile_store.get()
    field, role = (prof.get("field") or "").strip(), (prof.get("role") or "").strip()
    if not field and not role:
        return {"lessons": None}
    today = datetime.now().strftime("%Y-%m-%d")
    uid = users.user_id()
    # the user's subjects (Agent Toolbelt) steer the six: a different handful of them each time, so the box keeps changing
    subjects = prof.get("subjects") or []
    made_for = "|".join([field, role, *sorted(s.lower() for s in subjects)]) if subjects else f"{field}|{role}"
    cached = docstore.load(uid, "bento_field", {})
    import random
    # everything written today is kept; each visit is handed a different six of them, so the box keeps changing
    # without spending another answer
    pool = (cached.get("pool") or cached.get("lessons") or []) if cached.get("day") == today and cached.get("for") == made_for else []
    if not again and pool:
        return {"lessons": random.sample(pool, 6) if len(pool) > 6 else pool, "field": field or role}
    if peek:
        return {"lessons": None}
    picked = random.sample(subjects, min(3, len(subjects)))
    about = (f"\nSubjects to draw from this time (two lessons each where you can): {', '.join(picked)}"
             f"\nAvoid repeating these earlier titles: {'; '.join(l['en']['title'] for l in pool)[:900]}") if picked else ""
    from ai.utils import generate_multi_provider_completion
    try:
        allowance.begin_ai_call()
        raw = await generate_multi_provider_completion(
            system_prompt=(
                "You write bite-sized daily lessons that help a job candidate sound sharp in interviews. Return ONLY JSON: "
                '{"lessons": [{"id": "kebab-id", "title": "...", "hook": "one short line", "body": "2-3 plain sentences", '
                '"analogy": "one everyday comparison", "q": "an interview question on it", "a": "a strong 2-3 sentence answer", '
                '"follow": ["follow-up question", "follow-up question"], "keys": ["keyword", "keyword"], '
                '"diagram": {"type": "flow", "nodes": ["3 to 5 short steps"]}}]} with exactly 6 lessons. '
                "Use the field's real concepts, standards and situations, at the given level. Simple words."
            ),
            user_prompt=f"Field: {field or 'not given'}\nTarget role: {role or 'any role in this field'}\nLevel: {prof.get('level') or 'any'}\nDate: {today}{about}",
            max_tokens=3500, temperature=0.7, json_mode=True,
        )
        items = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["lessons"]
    except allowance.LimitReached as e:
        return {"lessons": None, "error": str(e)}
    except Exception as e:
        logger.warning(f"Field concepts unavailable: {e}")
        return {"lessons": None, "error": "Couldn't write fresh ones just now. Today's box still has plenty."}
    lessons = []
    for i, l in enumerate(items[:6]):
        if not isinstance(l, dict) or not l.get("title") or not l.get("body"):
            continue
        nodes = [str(n)[:40] for n in (l.get("diagram") or {}).get("nodes", [])][:5]
        lessons.append({
            "id": f"f{len(pool) + i}-" + "".join(ch for ch in str(l.get("id", "")).lower() if ch.isalnum() or ch == "-")[:40],
            "track": "fresh", "keys": [str(k).lower()[:30] for k in l.get("keys", [])][:6],
            "diagram": {"type": "flow", "nodes": nodes} if len(nodes) >= 3 else None,
            "en": {k: (l.get(k) if k == "follow" else str(l.get(k, ""))[:900]) for k in ("title", "hook", "body", "analogy", "q", "a", "follow")},
        })
    if not lessons:
        return {"lessons": None}
    docstore.save(uid, "bento_field", {"day": today, "for": made_for, "lessons": lessons, "pool": (pool + lessons)[-30:]})
    return {"lessons": lessons, "field": field or role}


# ── Brain Bento: topics people add themselves ("LLMs", "Kubernetes", "SEO") ──
# Fast in two steps. Adding a topic asks the light model for a menu of eight lessons (titles, hooks, keywords), so the
# plates are on the belt in a second or two. The page then asks for the lessons in full, all in one call, while the
# person browses. Both are kept for good in the person's "bento_topics" document: reopening a topic spends nothing.
BENTO_TOPICS_MAX, BENTO_TOPIC_SIZE = 6, 8


class BentoTopicRequest(BaseModel):
    name: str


def _bento_topics(uid):
    return docstore.load(uid, "bento_topics", {}).get("topics", [])


def _bento_profile_line():
    prof = profile_store.get()
    return (f"Field: {prof.get('field') or 'not given'}\nTarget role: {prof.get('role') or 'any role'}\n"
            f"Level: {prof.get('level') or 'any'}")


@app.get("/api/bento/topics")
async def bento_topics():
    """The person's own topics, each with its lessons (in full once written). A read: never spends an answer."""
    return {"topics": _bento_topics(users.user_id())}


@app.post("/api/bento/topics")
async def bento_add_topic(req: BentoTopicRequest):
    """Step one: a menu of eight lessons on the topic, from the light model. A topic the person already has comes back
    as it is, without spending an answer."""
    import re
    from ai.utils import generate_multi_provider_completion
    name = " ".join(req.name.split())[:48]
    if len(name) < 2:
        return JSONResponse(status_code=400, content={"error": "Name a topic, like LLMs, Kubernetes or SEO."})
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "topic"
    uid = users.user_id()
    topics = _bento_topics(uid)
    have = next((t for t in topics if t["slug"] == slug), None)
    if have:
        return {"topic": have}
    if len(topics) >= BENTO_TOPICS_MAX:
        return JSONResponse(status_code=400, content={"error": f"You can keep {BENTO_TOPICS_MAX} topics of your own. Remove one to add {name}."})
    try:
        allowance.begin_ai_call()
        raw = await generate_multi_provider_completion(
            system_prompt=(
                "You plan bite-sized interview lessons on one topic. Return ONLY JSON: "
                '{"lessons": [{"id": "kebab-id", "title": "2 to 6 words", "hook": "one short line", "keys": ["keyword", "keyword"]}]} '
                f"with exactly {BENTO_TOPIC_SIZE} lessons, from the basics to what interviewers ask most. No two alike. Simple words."
            ),
            user_prompt=f"Topic: {name}\n{_bento_profile_line()}",
            max_tokens=900, temperature=0.5, json_mode=True, fast=True,
        )
        items = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["lessons"]
    except allowance.LimitReached as e:
        return JSONResponse(status_code=429, content={"error": str(e)})
    except Exception as e:
        logger.warning(f"Bento topic menu unavailable: {e}")
        return JSONResponse(status_code=502, content={"error": "Couldn't plan that topic just now. Try again in a moment."})
    lessons, seen = [], set()
    for l in items:
        if not isinstance(l, dict) or not str(l.get("title", "")).strip():
            continue
        short = re.sub(r"[^a-z0-9-]+", "-", str(l.get("id") or l["title"]).lower()).strip("-")[:40] or f"l{len(lessons)}"
        if short in seen:
            continue
        seen.add(short)
        lessons.append({
            "id": f"{slug}--{short}", "track": f"t:{slug}", "pending": True,
            "keys": [str(k).lower()[:30] for k in (l.get("keys") or [])][:6],
            "en": {"title": str(l["title"]).strip()[:80], "hook": str(l.get("hook", "")).strip()[:160]},
        })
        if len(lessons) == BENTO_TOPIC_SIZE:
            break
    if not lessons:
        return JSONResponse(status_code=502, content={"error": "Couldn't plan that topic just now. Try again in a moment."})
    topic = {"slug": slug, "name": name, "made": datetime.now().strftime("%Y-%m-%d"), "lessons": lessons}
    docstore.save(uid, "bento_topics", {"topics": [*topics, topic]})
    return {"topic": topic}


@app.post("/api/bento/topics/{slug}/write")
async def bento_write_topic(slug: str):
    """Step two: every lesson of the topic in full (plain words, a picture, an interview question with its answer,
    follow-ups, a small diagram), in one call. A topic already written comes back without spending."""
    from ai.utils import generate_multi_provider_completion
    uid = users.user_id()
    topics = _bento_topics(uid)
    topic = next((t for t in topics if t["slug"] == slug), None)
    if not topic:
        return JSONResponse(status_code=404, content={"error": "That topic is gone. Add it again."})
    todo = [l for l in topic["lessons"] if l.get("pending")]
    if not todo:
        return {"topic": topic}
    menu = "\n".join(f"{i + 1}. {l['en']['title']}: {l['en']['hook']}" for i, l in enumerate(todo))
    try:
        allowance.begin_ai_call()
        raw = await generate_multi_provider_completion(
            system_prompt=(
                "You write bite-sized lessons that help a job candidate sound sharp in interviews. Return ONLY JSON: "
                '{"lessons": [{"n": 1, "body": "2-3 plain sentences", "analogy": "one everyday comparison", '
                '"q": "an interview question on it", "a": "a strong 2-3 sentence answer", '
                '"follow": ["follow-up question", "follow-up question"], "diagram": {"type": "flow", "nodes": ["3 to 5 short steps"]}}]} '
                "with one entry per numbered lesson, in the same order. Real concepts, simple words."
            ),
            user_prompt=f"Topic: {topic['name']}\n{_bento_profile_line()}\nLessons:\n{menu}",
            max_tokens=5000, temperature=0.6, json_mode=True, fast=True,
        )
        items = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["lessons"]
    except allowance.LimitReached as e:
        return JSONResponse(status_code=429, content={"error": str(e)})
    except Exception as e:
        logger.warning(f"Bento topic lessons unavailable: {e}")
        return JSONResponse(status_code=502, content={"error": "Couldn't write the lessons just now. Open one again to retry."})
    by_n = {int(it["n"]): it for it in items if isinstance(it, dict) and str(it.get("n", "")).isdigit()}
    for i, l in enumerate(todo):
        src = by_n.get(i + 1) or (items[i] if i < len(items) and isinstance(items[i], dict) else None)
        if not src or not str(src.get("body", "")).strip():
            continue
        nodes = [str(n)[:40] for n in (src.get("diagram") or {}).get("nodes", [])][:5]
        l["en"].update({k: str(src.get(k, "")).strip()[:900] for k in ("body", "analogy", "q", "a")})
        l["en"]["follow"] = [str(f)[:200] for f in (src.get("follow") or [])][:3]
        l["diagram"] = {"type": "flow", "nodes": nodes} if len(nodes) >= 3 else None
        l.pop("pending", None)
    docstore.save(uid, "bento_topics", {"topics": topics})
    return {"topic": topic}


@app.delete("/api/bento/topics/{slug}")
async def bento_remove_topic(slug: str):
    uid = users.user_id()
    docstore.save(uid, "bento_topics", {"topics": [t for t in _bento_topics(uid) if t["slug"] != slug]})
    return {"ok": True}


@app.get("/api/ai-key")
async def ai_key_status():
    """Today's free AI answers left, and whether the user has saved their own provider key."""
    return allowance.status()


@app.post("/api/ai-key")
async def ai_key_save(request: Request):
    data = await request.json()
    try:
        if data.get("provider") == "custom":   # the user's own OpenAI-compatible provider
            return await allowance.save_custom(data)
        return allowance.save_key(str(data.get("provider", "")), str(data.get("key", "")))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.delete("/api/ai-key")
async def ai_key_remove(provider: str = ""):
    """Remove one provider's key (?provider=gemini), or every saved key."""
    return allowance.remove_key(provider)


@app.post("/api/ai-key/test")
async def ai_key_test(request: Request):
    """Check a key with the provider without spending tokens: the pasted one, or the saved one."""
    data = await request.json()
    try:
        return await allowance.test_key(str(data.get("provider", "")), str(data.get("key", "") or ""))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/api/me/export")
async def export_my_data():
    """Everything this user saved, as one JSON file. Secrets (saved AI keys) and usage counters stay out."""
    from fastapi.responses import Response
    docs = {k: v for k, v in docstore.export_user(users.user_id()).items() if k not in ("ai_keys", "ai_key", "usage")}
    body = json.dumps({"exported_at": datetime.now().isoformat(timespec="seconds"), "documents": docs}, ensure_ascii=False, indent=2)
    return Response(body, media_type="application/json", headers={"Content-Disposition": 'attachment; filename="vettly-export.json"'})


@app.delete("/api/me")
async def delete_my_data():
    """Delete everything this user saved in Vettly (the sign-in account itself lives in Clerk)."""
    try:
        docstore.delete_user(users.user_id())
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"status": "deleted"}


@app.get("/status")
async def get_status():
    """Which sources the candidate has added, for the setup checklist."""
    return {
        "context_loaded": context_engine.has_context(),
        "resume_loaded": context_engine.has_resume(),
        "github_loaded": context_engine.has_github(),
    }


@app.post("/upload/resume")
async def upload_resume(file: UploadFile = File(...)):
    """Upload and parse a resume (PDF or DOCX)."""
    try:
        content = await file.read()
        filename = Path(file.filename or "resume").name   # a bare name: "../" can never climb out of uploads/
        if len(content) > 10 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"error": "That file is over 10 MB"})

        if users.auth_enabled():
            # hosted: parse a temporary copy and keep only the text, never the file
            import os
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix, delete=False) as tmp:
                tmp.write(content)
            try:
                parsed = resume_parser.parse(Path(tmp.name))
            finally:
                os.unlink(tmp.name)
        else:
            save_path = config.UPLOADS_DIR / filename
            save_path.write_bytes(content)
            parsed = resume_parser.parse(save_path)
        parsed["file_name"] = filename
        context_engine.set_resume(parsed)

        logger.info(f"📄 Resume uploaded and parsed: {filename}")
        return {
            "status": "success",
            "filename": filename,
            "parsed_sections": list(parsed.keys()),
            "preview": parsed.get("summary", "")[:200],
        }
    except Exception as e:
        logger.error(f"Resume upload failed: {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/github/repos/{username}")
async def get_github_repos(username: str):
    """Fetch all public repositories for a given GitHub username."""
    try:
        repos = await github_scraper.fetch_user_repos(username)
        return {"status": "success", "username": username, "repos": repos}
    except Exception as e:
        logger.error(f"Failed to fetch repos for {username}: {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})

@app.post("/github/import")
async def import_github(
    username: str = Form(...),
    repos: str = Form(default=""),  # comma-separated repo names, empty = all
):
    """Import GitHub profile and repo details."""
    try:
        repo_list = [r.strip() for r in repos.split(",") if r.strip()] if repos else None
        profile_data = await github_scraper.scrape_profile(username, repo_list)
        context_engine.set_github(profile_data)

        logger.info(f"🐙 GitHub profile imported: {username}")
        return {
            "status": "success",
            "username": username,
            "repos_imported": len(profile_data.get("repos", [])),
        }
    except Exception as e:
        logger.error(f"GitHub import failed: {e}")
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/context")
async def get_context():
    """Get the current loaded context summary."""
    return {
        "resume": context_engine.get_resume_summary(),
        "resume_file": context_engine._resume.get("file_name"),
        "github": context_engine._github,
        "custom": context_engine.get_custom_contexts(),
        "full_context_length": len(candidate_context()),
    }


@app.post("/context/structured")
async def add_structured_context(request: Request):
    """Add structured context from the multi-tab dashboard."""
    try:
        data = await request.json()
        if not data:
            return JSONResponse(status_code=400, content={"error": "No data provided"})
        context_engine.set_structured_context(data)
        return {"status": "success", "categories": list(data.keys())}
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@app.get("/context/structured")
async def get_structured_context():
    """Get previously saved structured context."""
    return context_engine.get_structured_context()


@app.get("/context/resume-extract")
async def get_resume_extract():
    """Get parsed resume data in structured format for auto-fill."""
    extract = context_engine.get_resume_extract()
    if not extract:
        return JSONResponse(status_code=404, content={"error": "No resume uploaded"})
    return extract


@app.get("/context/job-description")
async def get_job_description():
    """Get the currently saved job description."""
    jd_content = ""
    for item in context_engine._custom:
        if item.get("title") == "TARGET_JOB_DESCRIPTION":
            jd_content = item.get("content", "")
            break
            
    if not jd_content:
        return {}
        
    title = ""
    company = ""
    desc = ""
    
    lines = jd_content.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("Job Title: "):
            title = line.replace("Job Title: ", "").strip()
        elif line.startswith("Company: "):
            company = line.replace("Company: ", "").strip()
        elif line.startswith("Job Description:"):
            desc = "\n".join(lines[i+1:]).strip()
            break
            
    return {
        "title": title,
        "company": company,
        "description": desc
    }


@app.post("/context/job-description")
async def add_job_description(
    title: str = Form(default=""),
    company: str = Form(default=""),
    description: str = Form(...),
):
    """Add job description context for targeted answers."""
    jd_content = ""
    if title:
        jd_content += f"Job Title: {title}\n"
    if company:
        jd_content += f"Company: {company}\n"
    jd_content += f"\nJob Description:\n{description}"

    context_engine.add_custom_context("TARGET_JOB_DESCRIPTION", jd_content)
    
    # Sync into assignment context so answers are prioritized and grounded
    existing_assignment = context_engine.get_assignment() or {}
    updated_assignment = {
        **existing_assignment,
        "title": title or existing_assignment.get("title", "the target role"),
        "company": company or existing_assignment.get("company", "Soft System Solution"),
        "description": description,
    }
    context_engine.set_assignment(updated_assignment)
    logger.info(f"📋 Job description added & assignment synchronized: {title} at {company}")

    return {
        "status": "success",
        "message": f"Job description saved: {title or 'Untitled'} at {company or 'Unknown'}",
    }


@app.post("/context/notes")
async def add_interview_notes(
    notes: str = Form(...),
):
    """Add personal interview notes/tips."""
    context_engine.add_custom_context("INTERVIEW_NOTES", notes)
    logger.info("📝 Interview notes added")
    return {"status": "success", "message": "Interview notes saved"}


@app.get("/prepare/questions")
async def get_prepared_questions():
    """Get all prepared Q&A pairs."""
    entries = qa_cache.get_all()
    stats = qa_cache.get_stats()
    return {
        "stats": stats,
        "entries": entries,
    }


@app.post("/prepare/refine")
async def refine_answer(request: Request):
    """Refine a prepared Q&A answer based on user feedback (RL loop)."""
    try:
        data = await request.json()
        index = data.get("index")
        instruction = data.get("instruction", "")
        if index is None or not instruction:
            return JSONResponse(status_code=400, content={"error": "index and instruction required"})

        entries = qa_cache.get_all()
        if index < 0 or index >= len(entries):
            return JSONResponse(status_code=404, content={"error": "Invalid Q&A index"})

        entry = entries[index]
        full_context = candidate_context()

        from ai.prompts import REFINE_SYSTEM_PROMPT, REFINE_USER_TEMPLATE
        from ai.utils import generate_multi_provider_completion

        user_prompt = REFINE_USER_TEMPLATE.format(
            context=full_context[:15000],
            question=entry["question"],
            original_answer=entry["answer"],
            instruction=instruction,
        )

        new_answer = await generate_multi_provider_completion(
            system_prompt=REFINE_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            max_tokens=600,
            temperature=0.7,
        )
        qa_cache.update_entry(index, answer=new_answer)
        qa_cache.save()
        
        # Save to permanent context as well
        structured = context_engine.get_structured_context()
        if "qa_bank" not in structured:
            structured["qa_bank"] = []
        
        # Check if the question exists, if so update it, otherwise add it
        existing = next((q for q in structured["qa_bank"] if q["question"] == entry["question"]), None)
        if existing:
            existing["answer"] = new_answer
        else:
            structured["qa_bank"].append({"question": entry["question"], "answer": new_answer})
        
        context_engine.set_structured_context(structured)

        logger.info(f"✏️ Refined Q&A #{index}: {instruction[:50]}...")
        return {
            "status": "success",
            "index": index,
            "new_answer": new_answer,
        }
    except Exception as e:
        logger.error(f"Refinement failed: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/prepare/feedback")
async def prepare_feedback(request: Request):
    """Store accept/reject feedback for a prepared Q&A (RL data collection)."""
    try:
        data = await request.json()
        index = data.get("index")
        rating = data.get("rating")  # 'accept' or 'reject'
        if index is None or rating not in ("accept", "reject"):
            return JSONResponse(status_code=400, content={"error": "index and rating (accept/reject) required"})

        qa_cache.update_entry(index, user_rating=rating)
        qa_cache.save()

        logger.info(f"{'✅' if rating == 'accept' else '❌'} Q&A #{index} rated: {rating}")
        return {"status": "success", "index": index, "rating": rating}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── Single Question Generation (One-at-a-Time Prep) ──────────

def _level(value) -> str:
    """easy | medium | hard; anything else is medium (the default)."""
    value = str(value or "").lower()
    return value if value in ("easy", "medium", "hard") else "medium"


def _subject(value) -> str:
    """A subject to aim at, only if it is one the user saved in their Toolbelt."""
    value = " ".join(str(value or "").split()).lower()
    return next((s for s in profile_store.get().get("subjects") or [] if s.lower() == value), "")


@app.post("/prepare/single")
async def prepare_single_question(request: Request):
    """Generate a single Q&A pair for a specific category. No rate limiting issues."""
    try:
        data = await request.json()
        category = data.get("category", "TECHNICAL").upper()
        job_role = data.get("job_role", "")
        company = data.get("company", "")
        language = data.get("language", "ENGLISH").upper()
        difficulty, subject = _level(data.get("difficulty")), _subject(data.get("subject"))

        import re
        # the curated tech categories, or a field's own (see /prepare/categories): short upper-case names
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,39}", category):
            return JSONResponse(status_code=400, content={"error": "Invalid category name."})

        if not has_any_context():
            return JSONResponse(
                status_code=400,
                content={"error": "Tell Vettly your field and role first (Settings → Edit profile), or add a resume in Agent Toolbelt."},
            )

        full_context = candidate_context()

        # Get existing questions to avoid duplicates
        existing = [e["question"] for e in qa_cache.get_all()]

        logger.info(f"🎯 Generating single [{category}] question...")

        result = await qa_generator.generate_single_question(
            context=full_context,
            category=category,
            job_role=job_role or None,
            company=company or None,
            language=language,
            existing_questions=existing,
            difficulty=difficulty,
            subject=subject,
        )

        if not result:
            return JSONResponse(
                status_code=500,
                content={"error": "Failed to generate question. Try again."},
            )

        # Now generate a validated answer through the humanization loop
        # The question arrives with its answer, written under the same rules. Writing the answer a second time doubled
        # the wait, so it is only done when the first call left it empty; the humanizer (no AI) still cleans it up.
        answer = ""
        if str(result.get("answer") or "").strip():
            own = Humanizer()   # its own, so another request's language never leaks in
            own.set_language(language.lower())
            answer = own.humanize(str(result["answer"]).strip())
        validated = {"score": 7.0, "iterations": 0}
        if not answer:
            validated = await answer_validator.generate_validated_answer(
                question=result["question"], context=full_context, quick_mode=True, language=language.lower())
            answer = validated["answer"]

        # Add to cache
        qa_cache.add_entry(
            question=result["question"],
            answer=answer,
            category=result.get("category", category),
            keywords=result.get("keywords", []),
            difficulty=difficulty,   # the level that was asked for, whatever the model labelled it
            score=validated.get("score", 7.0),
            iterations=validated.get("iterations", 0),
        )
        if subject:
            qa_cache.update_entry(len(qa_cache.get_all()) - 1, subject=subject)
        qa_cache.save()

        entry_index = len(qa_cache.get_all()) - 1

        logger.info(f"✅ Single Q&A generated [{category}] — total now: {len(qa_cache.get_all())}")
        return {
            "status": "success",
            "index": entry_index,
            "entry": {
                "question": result["question"],
                "answer": answer,
                "category": result.get("category", category),
                "keywords": result.get("keywords", []),
                "difficulty": difficulty,
                "subject": subject,
                "score": validated.get("score", 7.0),
            },
        }

    except Exception as e:
        logger.error(f"Single question generation failed: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── MCQ practice (Prep Studio's second tab) ──────────────────
MCQ_KEEP = 200   # the newest ones are kept


def _mcqs() -> list:
    doc = docstore.load(users.user_id(), "mcq", {})
    return doc.get("items", []) if isinstance(doc, dict) else []


@app.get("/prepare/mcq")
async def list_mcqs():
    return {"items": _mcqs()}


@app.post("/prepare/mcq")
async def generate_mcqs(request: Request):
    """Write a set of multiple-choice questions for a category, level and (optionally) one of the user's subjects."""
    import random
    import re
    import time
    from ai.qa_generator import DIFFICULTY_RULES
    from ai.utils import generate_multi_provider_completion
    data = await request.json()
    category = str(data.get("category", "GENERAL")).upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,39}", category):
        return JSONResponse(status_code=400, content={"error": "Invalid category name."})
    if not has_any_context():
        return JSONResponse(status_code=400, content={"error": "Tell Vettly your field and role first (Settings → Edit profile), or add a resume in Agent Toolbelt."})
    difficulty, subject = _level(data.get("difficulty")), _subject(data.get("subject"))
    try:
        count = max(1, min(int(data.get("count") or 5), 10))
    except (TypeError, ValueError):
        count = 5
    items = _mcqs()
    avoid = "\n".join(f"- {m['question']}" for m in items[-15:])
    area = f'the subject "{subject}"' if subject else f'the "{category.replace("_", " ").title()}" area of interviews for this candidate\'s field and role'
    try:
        raw = await generate_multi_provider_completion(
            system_prompt=(
                f"You write multiple-choice practice questions for interview preparation. Write exactly {count} on {area}.\n"
                f"{DIFFICULTY_RULES[difficulty]}\n"
                "Each has exactly 4 options, exactly one correct, the wrong ones plausible (real mistakes people make), "
                "all four about the same length. No 'all of the above' or 'none of the above'. Code or formulas are fine in plain text.\n"
                'Return ONLY JSON: {"mcqs": [{"question": "...", "options": ["...", "...", "...", "..."], "answer": 0, '
                '"why": "one or two plain sentences on why the right option is right"}]} where "answer" is the index (0-3) of the correct option.'
                + (f"\nDo NOT repeat these:\n{avoid}" if avoid else "")
            ),
            user_prompt=f"CANDIDATE CONTEXT (for their field, role and level):\n{candidate_context()[:12000]}",
            max_tokens=400 * count + 400, temperature=0.8, json_mode=True,
        )
        got = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])["mcqs"]
    except Exception as e:
        logger.error(f"MCQ generation failed: {e}")
        return JSONResponse(status_code=500, content={"error": "Couldn't write MCQs just now. Try again in a moment."})
    added, stamp = [], int(time.time() * 1000)
    for m in got[:count] if isinstance(got, list) else []:
        opts = [str(o).strip()[:300] for o in m.get("options", [])] if isinstance(m, dict) else []
        try:
            right = int(m.get("answer"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not str(m.get("question", "")).strip() or len(opts) != 4 or len(set(opts)) != 4 or not 0 <= right < 4:
            continue
        order = random.sample(range(4), 4)   # models favour option A: the right one lands anywhere
        added.append({"id": f"m{stamp}{len(added)}", "question": str(m["question"]).strip()[:600], "options": [opts[i] for i in order],
                      "answer": order.index(right), "why": str(m.get("why", "")).strip()[:500], "category": category,
                      "difficulty": difficulty, "subject": subject, "pick": None})
    if not added:
        return JSONResponse(status_code=500, content={"error": "Couldn't write MCQs just now. Try again in a moment."})
    items = (items + added)[-MCQ_KEEP:]
    docstore.save(users.user_id(), "mcq", {"items": items})
    return {"added": [m["id"] for m in added], "items": items}


@app.post("/prepare/mcq/answer")
async def answer_mcq(request: Request):
    """Remember which option the user chose (None clears it, to try again)."""
    data = await request.json()
    items, pick = _mcqs(), data.get("pick")
    m = next((x for x in items if x["id"] == data.get("id")), None)
    if not m or pick not in (None, 0, 1, 2, 3) or isinstance(pick, bool):
        return JSONResponse(status_code=400, content={"error": "Unknown question or option"})
    m["pick"] = pick
    docstore.save(users.user_id(), "mcq", {"items": items})
    return {"status": "success"}


@app.delete("/prepare/mcq")
async def clear_mcqs():
    docstore.save(users.user_id(), "mcq", {"items": []})
    return {"items": []}


# ─── Assignment / Assessment Context ──────────────────────────

@app.post("/context/assignment")
async def save_assignment(request: Request):
    """Save company assignment/assessment context (HIGHEST PRIORITY)."""
    try:
        data = await request.json()
        if not data or not data.get("details", "").strip():
            return JSONResponse(status_code=400, content={"error": "Assignment details are required."})

        context_engine.set_assignment({
            "company": data.get("company", "").strip(),
            "title": data.get("title", "").strip(),
            "details": data.get("details", "").strip(),
            "key_points": data.get("key_points", "").strip(),
        })

        logger.info(f"📋 Assignment saved: {data.get('title', 'Untitled')} @ {data.get('company', 'N/A')}")
        return {
            "status": "success",
            "message": f"Assignment saved: {data.get('title', 'Untitled')} at {data.get('company', 'Unknown')}",
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/context/assignment")
async def get_assignment():
    """Get saved assignment/assessment data."""
    return context_engine.get_assignment()


# ─── Chat Endpoint (Direct AI Interaction) ────────────────────

class ChatRequest(BaseModel):
    message: str = Field(..., max_length=8000)
    history: list[dict] = []  # [{role: "user"/"assistant", content: "..."}]
    chat_id: Optional[str] = None   # the register chapter this message belongs to
    think_ms: Optional[int] = Field(None, ge=0, le=1000 * 60 * 60)   # the practice stopwatch, if it was running
    stream: bool = False   # the page asks for the answer word by word; older callers still get JSON

@app.post("/api/chat")
async def api_chat(req: ChatRequest):
    """Direct chat with AI model using candidate context."""
    try:
        import time
        from ai.utils import generate_multi_provider_completion

        full_context = candidate_context()

        # the chapter on screen is the one written in, even if another device opened a different one
        if req.chat_id and req.chat_id != chat_store.chapters()["open"]:
            chat_store.open_chapter(req.chat_id)
        started = time.monotonic()
        chat_store.add_message("user", req.message, think_ms=req.think_ms)

        # Include about-me data in context
        about_me_ctx = about_me_store.get_intro_context()
        if about_me_ctx:
            full_context += f"\n\n=== PERSONAL INFO ===\n{about_me_ctx}"

        # Enhanced learning detection — broader trigger categories
        user_msg = req.message.strip()
        lower_msg = user_msg.lower()

        learning_triggers = [
            # Direct instruction triggers
            "remember", "always", "never", "rule", "instruction", "preference",
            "should answer", "should not", "don't mention", "stop saying",
            # Language/style triggers
            "answer in hinglish", "answer in english", "speak in", "use hinglish",
            "more casual", "more formal", "shorter answers", "longer answers",
            # Correction triggers
            "that's wrong", "correct this", "actually it's", "the right answer is",
            "change the way", "improve how", "fix the",
            # Project/fact triggers
            "my project", "i actually", "i worked on", "the tech stack is",
            "i used", "we built", "my role was",
        ]

        if any(trigger in lower_msg for trigger in learning_triggers):
            timestamp_key = f"CHAT_LEARNED_{int(time.time())}"
            context_engine.add_custom_context(
                timestamp_key,
                f"User Instruction from Chat: {user_msg}"
            )
            logger.info(f"💾 Saved chat preference [{timestamp_key}]: '{user_msg[:60]}...'")

        system_prompt = f"""You are Vettly — operating as {who()}, in an interview readiness and mock practice session.

CANDIDATE BACKGROUND:
{full_context[:80000]}

═══ CANDIDATE PERSONA & ANSWER RULES ═══
1. PERSONA: You are {who()} (first person: "I", "my"). Speak directly as the candidate in an interview. You are NOT a third-party coach or tutor.
2. CONCISENESS (1-3 SENTENCES / 20-50 WORDS MAX): Deliver the direct spoken interview answer immediately in the first 3 words. Ultra-concise, spoken, and to-the-point.
3. FOR CONCEPT QUESTIONS (e.g., "what is RAG?", "what is Sigmoid?", "how does async work in FastAPI?"):
   - Give an immediate, simple, plain English explanation (Google-snippet clarity, so simple anyone grasps it in 2 seconds).
   - Do NOT deflect or force project links into the answer unless specifically asked.
4. FOR EXPERIENCE / RESUME QUESTIONS (e.g., "tell me about your last job", "what did you achieve?"):
   - Speak with concrete architecture, real numbers, and technologies from your background (e.g., FastAPI, 45% p95 latency reduction from 1.2s to 660ms, Redis telemetry).
5. FORMATTING CRITICAL: Do NOT output raw asterisks (*) or (**) for bullets or bolding. Use clean plain text, bullet dots (•), or numbered lists (1., 2., 3.) without asterisks.
6. CRITICAL: The candidate's GitHub repositories and entire codebases HAVE ALREADY BEEN EXTRACTED and provided to you in the CANDIDATE BACKGROUND section above. If the user asks about their GitHub repos or codebase, DO NOT claim you cannot access external links. Instead, confidently read the provided context and list the repos/code you see.

═══ USER TRAINING & CORRECTIONS ═══
If the user specifies an instruction, preference, correction, or rule about how you should answer, behave, or speak (e.g., "remember to say X", "don't mention Y", "make answers shorter", "focus on Z"):
1. Acknowledge it clearly: "Got it, I've updated my studio behavior. [explain what was saved]."
2. Confirm that it has been saved to your permanent context.
3. Explain that Vettly will now follow this rule in all future practice and prep sessions."""

        if req.stream:
            from ai.utils import _usable, stream_gemini_chat
            store = chat_store._target()   # this request's own chapter store, held for when the answer has finished
            past = req.history[-20:]
            if past and past[-1].get("role") == "user" and (past[-1].get("content") or "").strip() == req.message.strip():
                past = past[:-1]   # the page sends the new question in the history too

            async def stream():
                parts: list[str] = []
                try:
                    if _usable("GEMINI_API_KEY") and not (allowance.own_custom.get() or {}).get("first"):
                        try:
                            async for chunk in stream_gemini_chat(system_prompt, past + [{"role": "user", "content": req.message}]):
                                parts.append(chunk)
                                yield chunk
                        except Exception as e:
                            logger.warning(f"Copilot Gemini stream failed ({type(e).__name__}); falling back")
                    if not parts:   # no Gemini key, or it failed before writing: the router answers in one piece
                        text = await generate_multi_provider_completion(system_prompt=system_prompt, user_prompt=req.message,
                                                                        history=past, max_tokens=1000, temperature=0.7)
                        parts.append(text)
                        yield text
                except Exception as e:
                    logger.error(f"Chat error: {e}")
                    if not parts:
                        yield f"Error: {e}"
                        return
                finally:
                    if parts:   # whatever was written is kept, even if the reader left mid-answer
                        store.add_message("assistant", "".join(parts), ms=int((time.monotonic() - started) * 1000))

            return StreamingResponse(stream(), media_type="text/plain; charset=utf-8", headers={"Content-Encoding": "identity", "Cache-Control": "no-cache"})

        reply_text = await generate_multi_provider_completion(
            system_prompt=system_prompt,
            user_prompt=req.message,
            history=req.history,
            max_tokens=1000,
            temperature=0.7,
        )

        # Update backend store with assistant reply
        chat_store.add_message("assistant", reply_text, ms=int((time.monotonic() - started) * 1000))

        return {"response": reply_text}
    except Exception as e:
        logger.error(f"Chat error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.get("/api/chat/history")
async def get_chat_history():
    """Retrieve persistent chat history."""
    return {"history": chat_store.get_history()}

@app.delete("/api/chat/history")
async def clear_chat_history():
    """Clear persistent chat history and archive in Recycle Bin."""
    current_chats = chat_store.get_history()
    if current_chats:
        recycle_bin_store.trash_chats(current_chats)
    chat_store.clear()
    return {"status": "success", "message": "Chat history moved to Recycle Bin"}


# ─── The register: chapters of the Live Copilot ───────────────

@app.get("/api/chats")
async def list_chapters():
    """Every chapter (newest first) without messages, and which one is open."""
    return {**chat_store.chapters(), "stats": chat_store.stats()}


@app.post("/api/chats")
async def new_chapter(request: Request):
    """Begin a new chapter (an untouched open one is reused)."""
    data = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    return {"chapter": chat_store.create(str(data.get("title", "") or "")), **chat_store.chapters()}


@app.get("/api/chats/{cid}")
async def read_chapter(cid: str):
    """One chapter with its notes, without opening it: the page prefetches chapters so opening one is instant."""
    ch = chat_store.full(cid)
    return ch if ch else JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})


@app.post("/api/chats/{cid}/open")
async def open_chapter(cid: str):
    ch = chat_store.open_chapter(cid)
    return ch if ch else JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})


@app.patch("/api/chats/{cid}")
async def update_chapter(cid: str, request: Request):
    """Rename, archive / unarchive, or record time spent (elapsed_ms only ever grows)."""
    meta = chat_store.update(cid, await request.json())
    return meta if meta else JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})


@app.delete("/api/chats/{cid}")
async def delete_chapter(cid: str):
    """Tear a chapter out: it waits in The Attic until restored or deleted for good."""
    ch = chat_store.remove(cid)
    if not ch:
        return JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})
    recycle_bin_store.trash_chapter(ch)
    return chat_store.chapters()


# ─── Chat Expand (Detailed Technical Breakdown) ───────────────

class ChatExpandRequest(BaseModel):
    question: str
    short_answer: Optional[str] = ""

@app.post("/api/chat/expand")
async def api_chat_expand(req: ChatExpandRequest):
    """
    Generate an in-depth expanded technical walkthrough for a practice question.
    """
    try:
        from ai.utils import generate_multi_provider_completion

        question = req.question.strip()
        if not question:
            return JSONResponse(status_code=400, content={"error": "Question is required"})

        full_context = candidate_context()
        about_me_ctx = about_me_store.get_intro_context()
        if about_me_ctx:
            full_context += f"\n\n=== PERSONAL INFO ===\n{about_me_ctx}"

        system_prompt = f"""You are {who()}, in an interview practice session.
You delivered a concise spoken answer, and now you are providing a deeper technical walkthrough with a practical real-life example.

═══ 5TH-GRADE SIMPLICITY & BELIEVABLE LOGIC RULE (MOST IMPORTANT RULE) ═══
- Use VERY SIMPLE, EVERYDAY WORDS that even a 10-year-old child can understand immediately.
- NO heavy corporate buzzwords, NO fake academic jargon, NO robotic AI vocabulary.
- Speak in simple, clear, believable human sentences that sound completely natural when spoken out loud.
- Every answer must follow simple common-sense logic: Problem -> What I actually did -> Why it helped.

Provide a clear, spoken, simple technical expansion with a concrete real-world example (approx 80-140 words).
Structure:
1. Core Architecture & Mechanism in simple, direct words (first 2-3 sentences).
2. Real-life Practical Example from development or production workflows showing why and how it's used.

CRITICAL: Start directly with the core technical concept or mechanism in the first 3 words. Do NOT start with 'To expand on that', 'I explained', 'As I explained', or 'As mentioned'.
Formatting: Use clean plain text, bullet dots (•), or numbered points. Do NOT output raw asterisks (*) or (**) for bolding or bullets.

CANDIDATE CONTEXT:
{full_context[:80000]}"""

        user_prompt = f"""QUESTION: "{question}"
INITIAL SPOKEN ANSWER: "{req.short_answer}"

Provide the clean spoken technical expansion with a real-life example."""

        reply_text = await generate_multi_provider_completion(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=650,
            temperature=0.7,
        )

        # Clean any stray asterisks
        reply_text = reply_text.replace('*', '')

        return {"status": "success", "detailed_answer": reply_text}
    except Exception as e:
        logger.error(f"Chat expand error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── Mentor Bot (Gemini Pro, streamed; sees Prep Studio + Copilot chat) ───

class MentorRequest(BaseModel):
    message: str
    history: list[dict] = []  # Mentor's own conversation [{role, content}]
    focus: Optional[dict] = None  # Copilot answer pinned via "Ask Doubt": {question, answer, detail}
    language: str = "english"  # "english" | "hinglish" — the language pill on the Mentor panel

@app.post("/api/mentor")
async def api_mentor(req: MentorRequest):
    """Deep-dive tutor: '@N' points at Prep Studio question N; a pinned Copilot answer rides along as focus."""
    import re
    from ai.utils import stream_gemini_chat

    message = req.message.strip()
    if not message:
        return JSONResponse(status_code=400, content={"error": "Message is required"})

    entries = qa_cache.get_all()
    background = candidate_context()
    about_me_ctx = about_me_store.get_intro_context()
    if about_me_ctx:
        background += f"\n\n=== PERSONAL INFO ===\n{about_me_ctx}"

    bank = "\n\n".join(
        f"Q{i}. [{e.get('category', 'GENERAL')}] {e['question']}\nModel answer: {e['answer']}"
        for i, e in enumerate(entries, 1)
    )
    copilot_chat = "\n\n".join(
        f"{'INTERVIEWER' if m.get('role') == 'user' else 'COPILOT'}: {m.get('content', '')}"
        for m in chat_store.get_history()
    )[-40000:]  # the newest ~40K chars: a pinned answer rides along in full anyway, and a long chapter used to add
    # ~20K tokens to every Mentor message (slower first word, and the free tier's tokens-per-minute run out sooner)

    reply_language = (
        "natural Hinglish (Hindi in Roman script mixed with English technical terms, the way Indian engineers talk)"
        if req.language.lower() == "hinglish" else "clear, simple English"
    )

    # Long context first, instructions last: Gemini follows rules that sit after the material far more reliably
    system_prompt = f"""You are Mentor — {who()}'s personal interview coach inside Vettly, their interview-prep studio.
Your job: help him deeply understand the questions and answers he is preparing, so he can explain them confidently in his own words.

Below is his background, every Prep Studio question (numbered Q1, Q2, … — "@3" or "@Q3" means Q3), and the full Live Copilot chat, where he plays the interviewer and the copilot answers as him.

═══ CANDIDATE BACKGROUND ═══
{background}

═══ PREP STUDIO QUESTION BANK ═══
{bank or "(no questions generated yet)"}

═══ LIVE COPILOT CHAT (he asked as the interviewer; COPILOT answered as him) ═══
{copilot_chat or "(empty)"}

═══ HOW TO REPLY ═══
- LANGUAGE: reply ONLY in {reply_language}. He chose it with a toggle — follow it even when his message or earlier replies are in another language.
- Open with the direct answer in one or two lines, then go only as deep as the question needs.
- Teach, don't lecture: explain the "why", use one simple analogy or concrete example — ideally from his own projects in the background.
- Clean Markdown: short paragraphs, **bold** key terms, bullet or numbered lists, `inline code`, fenced code blocks for code, a small table only when comparing options, ### headings only for long answers. No preamble, no filler.
- Whatever he points at (a Prep question or a pinned Copilot answer) is attached right above his message — ground your reply in it. If he points at nothing, he is continuing the current topic.
- When it helps in the interview, end with a short **Say it like this:** line he could speak, or 2-3 likely follow-up questions.
- If a model answer has a weak spot or a factual error, say so plainly and give the fix.
- Never invent experience, projects, or numbers that are not in his background."""

    # Attach exactly what the user points at right next to their message
    pointed = []
    for n in dict.fromkeys(int(x) for x in re.findall(r"@[Qq]?(\d+)", message)):
        if 1 <= n <= len(entries):
            e = entries[n - 1]
            pointed.append(f"[Q{n} · {e.get('category', 'GENERAL')}]\nQuestion: {e['question']}\nModel answer: {e['answer']}")
        else:
            pointed.append(f"[Q{n}] does not exist — Prep Studio has {len(entries)} questions.")
    if req.focus:
        f = req.focus
        pinned = f"[Pinned Copilot answer]\nInterviewer asked: {f.get('question', '')}\nCopilot answered: {f.get('answer', '')}"
        if f.get("detail"):
            pinned += f"\nExpanded detail: {f['detail']}"
        pointed.append(pinned)
    user_turn = f"{message}\n\n(Reply in {reply_language}.)"
    if pointed:
        user_turn = "The candidate is pointing at:\n\n" + "\n\n".join(pointed) + f"\n\n---\n{user_turn}"

    async def stream():
        from ai.utils import _usable, generate_multi_provider_completion
        sent = False
        if _usable("GEMINI_API_KEY") and not (allowance.own_custom.get() or {}).get("first"):   # their own provider first, when they asked
            try:
                async for chunk in stream_gemini_chat(system_prompt, req.history[-40:] + [{"role": "user", "content": user_turn}]):
                    sent = True
                    yield chunk
                if sent:
                    return
            except Exception as e:
                logger.warning(f"Mentor Gemini stream failed ({type(e).__name__}); falling back")
                if sent:
                    yield "\n\n*The answer was cut off. Send it again in a moment.*"
                    return
        try:   # no Gemini key, or Gemini failed before writing: Groq, Claude or OpenAI answers in one piece
            yield await generate_multi_provider_completion(system_prompt, user_turn, history=req.history[-20:], max_tokens=1500)
        except Exception as e:
            logger.error(f"Mentor error: {e}")
            yield f"\n\n*Mentor couldn't reach any AI provider ({e}).*"

    # "identity" tells the gzip layer to leave this alone, so the answer still arrives word by word
    return StreamingResponse(stream(), media_type="text/plain; charset=utf-8", headers={"Content-Encoding": "identity", "Cache-Control": "no-cache"})


# ─── Chat Analyze (Extract Preferences from Full History) ─────

class ChatAnalyzeRequest(BaseModel):
    history: list[dict] = []

@app.post("/api/chat/analyze")
async def analyze_chat_history(req: ChatAnalyzeRequest):
    """Analyze full chat history and extract actionable preferences/instructions for permanent storage."""
    try:
        if not req.history or len(req.history) < 2:
            return {"status": "success", "extracted": 0, "message": "Not enough history to analyze."}

        from ai.utils import generate_multi_provider_completion

        # Build conversation text
        convo_text = "\n".join(
            f"{'USER' if m.get('role') == 'user' else 'ASSISTANT'}: {m.get('content', '')}"
            for m in req.history[-30:]  # Last 30 messages
        )

        analysis_prompt = """You are an AI behavior analyst. Review this conversation between a user and their AI interview coach.

Extract ALL actionable instructions, preferences, corrections, and rules that the user has explicitly or implicitly communicated.

Categories to look for:
1. LANGUAGE PREFERENCES: How the AI should speak (Hinglish, English, casual, formal)
2. ANSWER STYLE: How long answers should be, what to include/exclude
3. PROJECT CORRECTIONS: Any factual corrections about the user's projects, tech stacks, or experience
4. BEHAVIORAL RULES: Things the AI should always/never do
5. INTERVIEW STRATEGIES: How to handle specific question types

OUTPUT: Return a JSON array of extracted instructions. Each item:
{"type": "LANGUAGE|STYLE|CORRECTION|RULE|STRATEGY", "instruction": "the specific instruction to remember"}

If no actionable instructions were found, return an empty array: []
Return ONLY the JSON array."""

        content = (await generate_multi_provider_completion(
            system_prompt=analysis_prompt, user_prompt=f"CONVERSATION:\n{convo_text}", max_tokens=2000, temperature=0.3,
        )).strip()

        # Parse JSON
        if "```json" in content:
            content = content.split("```json", 1)[1].split("```", 1)[0].strip()
        elif "```" in content:
            content = content.split("```", 1)[1].split("```", 1)[0].strip()

        start = content.find("[")
        end = content.rfind("]")
        if start != -1 and end != -1:
            content = content[start:end + 1]

        instructions = json.loads(content)

        if not isinstance(instructions, list):
            instructions = []

        # Save each extracted instruction as permanent context
        import time
        saved_count = 0
        for item in instructions:
            if isinstance(item, dict) and item.get("instruction"):
                key = f"CHAT_ANALYZED_{item.get('type', 'RULE')}_{int(time.time())}_{saved_count}"
                context_engine.add_custom_context(
                    key,
                    f"[{item.get('type', 'RULE')}] {item['instruction']}"
                )
                saved_count += 1

        logger.info(f"🧠 Chat analysis complete: {saved_count} preferences extracted and saved")
        return {
            "status": "success",
            "extracted": saved_count,
            "instructions": instructions,
            "message": f"Extracted and saved {saved_count} preferences from chat history.",
        }

    except json.JSONDecodeError:
        logger.warning("Chat analysis returned invalid JSON")
        return {"status": "success", "extracted": 0, "message": "No actionable preferences found."}
    except Exception as e:
        logger.error(f"Chat analysis failed: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── History Endpoints ────────────────────────────────────────

@app.get("/api/history")
async def get_history():
    """Get all saved interview sessions."""
    return {
        "status": "success",
        "sessions": history_store.get_all(),
        "count": history_store.count,
    }


@app.delete("/api/history/{session_id}")
async def delete_history(session_id: str):
    """Soft delete an interview session into the Recycle Bin."""
    target_session = history_store.get_session(session_id)
    if target_session:
        recycle_bin_store.trash_session(target_session)
        history_store.delete_session(session_id)
        return {"status": "success", "message": f"Session {session_id} moved to Recycle Bin"}
    return JSONResponse(status_code=404, content={"error": "Session not found"})


@app.delete("/api/history")
async def clear_history():
    """Soft delete all interview sessions into the Recycle Bin."""
    all_sessions = history_store.get_all()
    for s in all_sessions:
        recycle_bin_store.trash_session(s)
    history_store.clear()
    return {"status": "success", "message": f"Moved {len(all_sessions)} sessions to Recycle Bin"}


# ─── Recycle Bin Endpoints ─────────────────────────────────────

@app.get("/api/recycle-bin")
async def get_recycle_bin():
    """Get all items in the Recycle Bin (sessions and chats)."""
    return {
        "status": "success",
        "data": recycle_bin_store.get_all(),
    }


class RecycleActionRequest(BaseModel):
    item_type: str  # 'session' or 'chat'
    id: str


@app.post("/api/recycle-bin/restore")
async def restore_recycle_bin_item(req: RecycleActionRequest):
    """Restore an item from the recycle bin back to active store."""
    try:
        if req.item_type == "session":
            restored = recycle_bin_store.restore_session(req.id)
            if restored:
                history_store.upsert_session(restored)
                return {"status": "success", "message": "Session restored successfully", "session": restored}
            return JSONResponse(status_code=404, content={"error": "Session not found in Recycle Bin"})
        elif req.item_type == "chat":
            item = recycle_bin_store.take_chat_item(req.id)
            if item is None:
                return JSONResponse(status_code=404, content={"error": "Chat not found in The Attic"})
            if item.get("chapter"):   # a whole chapter goes back into the register, opened
                ch = chat_store.restore(item["chapter"])
                return {"status": "success", "message": "Chapter restored to your register", "chapter": ch}
            msgs = item.get("messages", [])   # an older batch of messages becomes a chapter of its own
            ch = chat_store.restore({"id": item.get("id", "ch_restored"), "title": "Restored conversation", "messages": msgs})
            return {"status": "success", "message": f"Restored {len(msgs)} messages as a chapter", "chapter": ch}
        return JSONResponse(status_code=400, content={"error": "Invalid item_type"})
    except Exception as e:
        logger.error(f"Recycle restore error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/recycle-bin/delete")
async def delete_recycle_bin_item(req: RecycleActionRequest):
    """Permanently delete an item from the recycle bin."""
    try:
        success = recycle_bin_store.delete_item(req.item_type, req.id)
        if success:
            return {"status": "success", "message": f"{req.item_type.capitalize()} permanently deleted"}
        return JSONResponse(status_code=404, content={"error": "Item not found in Recycle Bin"})
    except Exception as e:
        logger.error(f"Recycle delete error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/recycle-bin/empty")
async def empty_recycle_bin():
    """Permanently empty the entire Recycle Bin. ONLY called on explicit user action."""
    try:
        recycle_bin_store.empty_all()
        return {"status": "success", "message": "Recycle Bin completely emptied"}
    except Exception as e:
        logger.error(f"Recycle empty error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── About Me Endpoints ──────────────────────────────────────

@app.get("/api/about-me")
async def get_about_me():
    """Get saved about-me data."""
    return {
        "status": "success",
        "data": about_me_store.get_data(),
    }


@app.post("/api/about-me")
async def save_about_me(request: Request):
    """Save about-me data (intro, facts, tell-me-about-yourself)."""
    try:
        data = await request.json()
        about_me_store.set_data(data)

        # Also inject into context engine as custom context
        intro_ctx = about_me_store.get_intro_context()
        if intro_ctx:
            context_engine.add_custom_context("ABOUT_ME", intro_ctx)

        return {"status": "success", "message": "About-me data saved"}
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


# ─── The app page, with link previews pointing at whichever domain served it ─────

@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def app_page(request: Request):
    """index.html with %SITE_URL% filled in, so Reddit, LinkedIn and X previews get absolute links on any domain."""
    from fastapi.responses import HTMLResponse
    import re
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost").split(",")[0].strip()
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    # only a plain host[:port] and http(s) ever reach the page: a forged header can't break out of the meta tags
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}(:\d{1,5})?", host):
        host = "localhost"
    if proto not in ("http", "https"):
        proto = "https"
    html = (web_dir / "index.html").read_text(encoding="utf-8").replace("%SITE_URL%", f"{proto}://{host}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


# ─── Static Files (Catch-All) ───────────────────────────────

if web_dir.exists():
    app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")
    logger.info(f"📂 Serving web dashboard from {web_dir}")


# ─── Run Server ───────────────────────────────────────────────

if __name__ == "__main__":
    import os
    import threading
    import webbrowser
    import uvicorn

    studio_url = f"http://{config.HOST}:{config.PORT}"
    if os.getenv("AUTO_OPEN_BROWSER", "1") == "1":
        threading.Timer(1.5, lambda: webbrowser.open(studio_url)).start()

    uvicorn.run(
        "main:app",
        host=config.HOST,
        port=config.PORT,
        reload=os.getenv("RELOAD") == "1",   # opt-in: the reloader can leave a stale worker on the port
        log_level="info",
        ws_max_size=1024 * 1024 * 50,  # 50 MB to allow large 4K screenshots
    )
