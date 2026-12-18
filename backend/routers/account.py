"""Account routes: health, client config, profile and subjects, preferences, saved AI keys, export and delete."""

import json
import logging
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

import allowance
import config
import docstore
import users
from ai import utils as llm
from state import context_engine, profile_store

logger = logging.getLogger("vettly.account")
router = APIRouter()


@router.get("/api/health")
def health():
    return {
        "status": "running",
        "name": "Vettly",
        "version": "1.0.0",
        "provider": config.get_active_llm_provider(),
        "context_loaded": users.has_user() and context_engine.has_context(),
    }


@router.get("/api/config")
def client_config():
    """What the web app needs before anyone signs in: whether sign-in is on, and Clerk's public key."""
    if not users.auth_enabled():
        return {"auth": "unconfigured" if config.HOSTED else "none"}
    return {
        "auth": "clerk",
        "clerk_publishable_key": config.CLERK_PUBLISHABLE_KEY,
        "clerk_frontend_api": users.frontend_api(),
    }


@router.get("/api/profile")
def get_profile():
    """The user's name, field, target role and level (empty until onboarding)."""
    return profile_store.get()


@router.post("/api/profile")
async def save_profile(request: Request):
    """Save onboarding answers; prompts, prep categories and daily concepts follow them."""
    return await users.off_loop(profile_store.update, await request.json())


@router.post("/api/subjects")
async def save_subjects(request: Request):
    """Subjects to practise (Agent Toolbelt): Prep Studio can aim a question or MCQs at one, Brain Bento follows them."""
    return {"subjects": await users.off_loop(profile_store.set_subjects, (await request.json()).get("subjects"))}


@router.get("/api/subjects/suggest")
async def suggest_subjects():
    """The role kit: subjects that interviews for this user's field and role really test today, written by the AI
    once per field + role and kept on the profile. Someone with no subjects yet gets the first five added for them
    (once per role; they can remove any), so Prep Studio's subject picker and filters and Brain Bento fit the role
    from the start. No AI key or no answers left: nothing is suggested and nothing is spent."""
    prof = await users.off_loop(profile_store.get)
    field, role = (prof.get("field") or "").strip(), (prof.get("role") or "").strip()
    if not field and not role:
        return {"suggested": [], "subjects": prof.get("subjects") or []}
    key = f"{field}|{role}|{prof.get('level') or ''}".lower()
    kit = prof.get("kit") or {}
    if kit.get("for") != key:
        try:
            await users.off_loop(allowance.begin_ai_call)
            raw = await llm.generate_multi_provider_completion(
                system_prompt=(
                    "You advise job candidates on what interviews test today. Return ONLY JSON: "
                    '{"subjects": [{"name": "1-3 words", "why": "one short line: how interviews for this role use it"}]} '
                    "with exactly 10 subjects for the given field, target role and level. Order them by how often they come up. "
                    "Cover the role's core craft AND the tools and tech now expected around it, even from outside the field "
                    "(for example an MBA aiming at product management is asked about SQL, product metrics, A/B testing, "
                    "Excel, basic Python and AI tools). Names are short, concrete and distinct: no sentences, no duplicates."
                ),
                user_prompt=f"Field: {field or 'not given'}\nTarget role: {role or 'any role in this field'}\nLevel: {prof.get('level') or 'any'}",
                max_tokens=900,
                temperature=0.4,
                json_mode=True,
                fast=True,
            )
            items = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])["subjects"]
        except Exception as e:  # no key, no answers left, or a bad reply: the page keeps its plain suggestions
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
            await users.off_loop(
                profile_store.set_subjects, [s["name"] for s in kit["subjects"][:5]]
            )  # saves the profile too
            seeded = True
        else:
            await users.off_loop(docstore.save, users.user_id(), "profile", prof)
        return {
            "suggested": kit["subjects"],
            "subjects": prof.get("subjects") or [],
            "seeded": seeded,
            "role": role or field,
        }
    return {
        "suggested": kit.get("subjects", []),
        "subjects": prof.get("subjects") or [],
        "seeded": False,
        "role": role or field,
    }


@router.post("/api/prefs")
async def save_prefs(request: Request):
    """Per-account preferences, such as hidden optional tabs."""
    return {"prefs": await users.off_loop(profile_store.set_prefs, await request.json())}


@router.get("/api/ai-key")
def ai_key_status():
    """Today's free AI answers left, and whether the user has saved their own provider key."""
    return allowance.status()


@router.post("/api/ai-key")
async def ai_key_save(request: Request):
    """Save a key for one provider, or the user's own OpenAI-compatible endpoint."""
    data = await request.json()
    try:
        if data.get("provider") == "custom":  # the user's own OpenAI-compatible provider
            return await allowance.save_custom(data)
        return await users.off_loop(allowance.save_key, str(data.get("provider", "")), str(data.get("key", "")))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.delete("/api/ai-key")
def ai_key_remove(provider: str = ""):
    """Remove one provider's key (?provider=gemini), or every saved key."""
    return allowance.remove_key(provider)


@router.post("/api/ai-key/test")
async def ai_key_test(request: Request):
    """Check a key with the provider without spending tokens: the pasted one, or the saved one."""
    data = await request.json()
    try:
        return await allowance.test_key(str(data.get("provider", "")), str(data.get("key", "") or ""))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.get("/api/me/export")
def export_my_data():
    """Everything this user saved, as one JSON file. Secrets (saved AI keys) and usage counters stay out."""
    docs = {k: v for k, v in docstore.export_user(users.user_id()).items() if k not in ("ai_keys", "ai_key", "usage")}
    body = json.dumps(
        {"exported_at": datetime.now().isoformat(timespec="seconds"), "documents": docs}, ensure_ascii=False, indent=2
    )
    return Response(
        body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="vettly-export.json"'},
    )


@router.delete("/api/me")
def delete_my_data():
    """Delete everything this user saved in Vettly (the sign-in account itself lives in Clerk)."""
    try:
        docstore.delete_user(users.user_id())
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    return {"status": "deleted"}
