"""Prep Studio routes: field categories, single questions with answers, refining and rating them, and MCQs."""

import json
import logging
import random
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import allowance
import docstore
import users
from ai import utils as llm
from ai.humanizer import Humanizer
from ai.prompts import REFINE_SYSTEM_PROMPT, REFINE_USER_TEMPLATE
from ai.qa_generator import DIFFICULTY_RULES
from state import (
    answer_validator,
    candidate_context,
    context_engine,
    has_any_context,
    profile_store,
    qa_cache,
    qa_generator,
)

logger = logging.getLogger("vettly.prep")
router = APIRouter()


TECH_FIELDS = ("", "technology", "software", "it", "engineering")


@router.get("/prepare/categories")
async def prep_categories():
    """Prep Studio's category tiles for this user's field: None keeps the curated tech set, otherwise eight
    AI-written categories for their field and role, cached in the profile until either changes."""
    prof = await users.off_loop(profile_store.get)
    field, role = (prof.get("field") or "").strip(), (prof.get("role") or "").strip()
    if field.lower() in TECH_FIELDS:
        return {"categories": None}
    key = f"{field}|{role}".lower()
    cached = prof.get("categories")
    if cached and prof.get("categories_for") == key:
        return {"categories": cached}
    try:
        await users.off_loop(allowance.begin_ai_call)
        raw = await llm.generate_multi_provider_completion(
            system_prompt=(
                "You design interview practice categories. Return ONLY a JSON object: "
                '{"categories": [{"id": "UPPER_SNAKE_ID", "label": "Two or three words"}]} with exactly 8 categories '
                "that real interviewers use for this field and role. The first must be GENERAL (label: All-in-One) "
                "and include BEHAVIORAL and HR_CULTURE_FIT. Use the field's own words."
            ),
            user_prompt=f"Field: {field}\nTarget role: {role or 'any role in this field'}\nLevel: {prof.get('level') or 'any'}",
            max_tokens=600,
            temperature=0.4,
            json_mode=True,
            fast=True,
        )
    except Exception as e:  # no AI key yet, or the provider is down: keep the standard tiles
        logger.warning(f"Field categories unavailable: {e}")
        return {"categories": None}
    try:
        items = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])["categories"]
        cats = []
        for c in items:
            cid = re.sub(r"[^A-Z0-9_]", "_", str(c.get("id", "")).upper())[:40].strip("_")
            if re.fullmatch(r"[A-Z][A-Z0-9_]{1,39}", cid) and cid not in [x["id"] for x in cats]:
                cats.append({"id": cid, "label": str(c.get("label", cid.title()))[:32]})
        cats = cats[:9]
    except Exception:
        return {"categories": None}
    profile_store.get().update({"categories": cats, "categories_for": key})
    await users.off_loop(docstore.save, users.user_id(), "profile", profile_store.get())
    return {"categories": cats}


@router.get("/prepare/questions")
def get_prepared_questions():
    """The whole question bank, with counts per category."""
    return {"stats": qa_cache.get_stats(), "entries": qa_cache.get_all()}


@router.post("/prepare/refine")
async def refine_answer(request: Request):
    """Rewrite one prepared answer the way the user asks, and keep it in their Q&A bank."""
    try:
        data = await request.json()
        index = data.get("index")
        instruction = data.get("instruction", "")
        if index is None or not instruction:
            return JSONResponse(status_code=400, content={"error": "index and instruction required"})

        entries = await users.off_loop(qa_cache.get_all)
        if index < 0 or index >= len(entries):
            return JSONResponse(status_code=404, content={"error": "Invalid Q&A index"})

        entry = entries[index]
        full_context = await users.off_loop(candidate_context)
        user_prompt = REFINE_USER_TEMPLATE.format(
            context=full_context[:15000],
            question=entry["question"],
            original_answer=entry["answer"],
            instruction=instruction,
        )

        new_answer = await llm.generate_multi_provider_completion(
            system_prompt=REFINE_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            max_tokens=600,
            temperature=0.7,
        )
        qa_cache.update_entry(index, answer=new_answer)
        await users.off_loop(qa_cache.save)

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

        await users.off_loop(context_engine.set_structured_context, structured)

        logger.info(f"Refined Q&A #{index}: {instruction[:50]}...")
        return {
            "status": "success",
            "index": index,
            "new_answer": new_answer,
        }
    except Exception as e:
        logger.error(f"Refinement failed: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/prepare/feedback")
async def prepare_feedback(request: Request):
    """Remember whether the user accepted or rejected an answer."""
    try:
        data = await request.json()
        index = data.get("index")
        rating = data.get("rating")  # 'accept' or 'reject'
        if index is None or rating not in ("accept", "reject"):
            return JSONResponse(status_code=400, content={"error": "index and rating (accept/reject) required"})

        await users.off_loop(qa_cache.update_entry, index, user_rating=rating)
        await users.off_loop(qa_cache.save)

        logger.info(f"Q&A #{index} rated: {rating}")
        return {"status": "success", "index": index, "rating": rating}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


# ─── One question at a time ───────────────────────────────────


def _level(value) -> str:
    """easy | medium | hard; anything else is medium (the default)."""
    value = str(value or "").lower()
    return value if value in ("easy", "medium", "hard") else "medium"


def _subject(value) -> str:
    """A subject to aim at, only if it is one the user saved in their Toolbelt."""
    value = " ".join(str(value or "").split()).lower()
    return next((s for s in profile_store.get().get("subjects") or [] if s.lower() == value), "")


@router.post("/prepare/single")
async def prepare_single_question(request: Request):
    """One new question with its answer, for a category, level and (optionally) one of the user's subjects."""
    try:
        data = await request.json()
        category = data.get("category", "TECHNICAL").upper()
        job_role = data.get("job_role", "")
        company = data.get("company", "")
        language = data.get("language", "ENGLISH").upper()
        difficulty, subject = _level(data.get("difficulty")), await users.off_loop(_subject, data.get("subject"))

        # the curated tech categories, or a field's own (see /prepare/categories): short upper-case names
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,39}", category):
            return JSONResponse(status_code=400, content={"error": "Invalid category name."})

        if not await users.off_loop(has_any_context):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "Tell Vettly your field and role first (Settings → Edit profile), or add a resume in Agent Toolbelt."
                },
            )

        full_context = await users.off_loop(candidate_context)

        # Get existing questions to avoid duplicates
        existing = [e["question"] for e in await users.off_loop(qa_cache.get_all)]

        logger.info(f"Generating single [{category}] question...")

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

        # The question arrives with its answer, written under the same rules. Writing the answer a second time doubled
        # the wait, so it is only done when the first call left it empty; the humanizer (no AI) still cleans it up.
        answer = ""
        if str(result.get("answer") or "").strip():
            own = Humanizer()  # its own, so another request's language never leaks in
            own.set_language(language.lower())
            answer = own.humanize(str(result["answer"]).strip())
        validated = {"score": 7.0, "iterations": 0}
        if not answer:
            validated = await answer_validator.generate_validated_answer(
                question=result["question"], context=full_context, quick_mode=True, language=language.lower()
            )
            answer = validated["answer"]

        # Add to cache
        qa_cache.add_entry(
            question=result["question"],
            answer=answer,
            category=result.get("category", category),
            keywords=result.get("keywords", []),
            difficulty=difficulty,  # the level that was asked for, whatever the model labelled it
            score=validated.get("score", 7.0),
            iterations=validated.get("iterations", 0),
        )
        if subject:
            qa_cache.update_entry(len(qa_cache.get_all()) - 1, subject=subject)
        await users.off_loop(qa_cache.save)

        entry_index = len(qa_cache.get_all()) - 1

        logger.info(f"Single Q&A generated [{category}] — total now: {len(qa_cache.get_all())}")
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
MCQ_KEEP = 200  # the newest ones are kept


def _mcqs() -> list:
    doc = docstore.load(users.user_id(), "mcq", {})
    return doc.get("items", []) if isinstance(doc, dict) else []


@router.get("/prepare/mcq")
def list_mcqs():
    return {"items": _mcqs()}


@router.post("/prepare/mcq")
async def generate_mcqs(request: Request):
    """Write a set of multiple-choice questions for a category, level and (optionally) one of the user's subjects."""
    data = await request.json()
    category = str(data.get("category", "GENERAL")).upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,39}", category):
        return JSONResponse(status_code=400, content={"error": "Invalid category name."})
    if not await users.off_loop(has_any_context):
        return JSONResponse(
            status_code=400,
            content={
                "error": "Tell Vettly your field and role first (Settings → Edit profile), or add a resume in Agent Toolbelt."
            },
        )
    difficulty, subject = _level(data.get("difficulty")), await users.off_loop(_subject, data.get("subject"))
    try:
        count = max(1, min(int(data.get("count") or 5), 10))
    except (TypeError, ValueError):
        count = 5
    items = await users.off_loop(_mcqs)
    avoid = "\n".join(f"- {m['question']}" for m in items[-15:])
    area = (
        f'the subject "{subject}"'
        if subject
        else f'the "{category.replace("_", " ").title()}" area of interviews for this candidate\'s field and role'
    )
    try:
        raw = await llm.generate_multi_provider_completion(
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
            max_tokens=400 * count + 400,
            temperature=0.8,
            json_mode=True,
        )
        got = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])["mcqs"]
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
        order = random.sample(range(4), 4)  # models favour option A: the right one lands anywhere
        added.append(
            {
                "id": f"m{stamp}{len(added)}",
                "question": str(m["question"]).strip()[:600],
                "options": [opts[i] for i in order],
                "answer": order.index(right),
                "why": str(m.get("why", "")).strip()[:500],
                "category": category,
                "difficulty": difficulty,
                "subject": subject,
                "pick": None,
            }
        )
    if not added:
        return JSONResponse(status_code=500, content={"error": "Couldn't write MCQs just now. Try again in a moment."})
    items = (items + added)[-MCQ_KEEP:]
    await users.off_loop(docstore.save, users.user_id(), "mcq", {"items": items})
    return {"added": [m["id"] for m in added], "items": items}


@router.post("/prepare/mcq/answer")
async def answer_mcq(request: Request):
    """Remember which option the user chose (None clears it, to try again)."""
    data = await request.json()
    items, pick = await users.off_loop(_mcqs), data.get("pick")
    m = next((x for x in items if x["id"] == data.get("id")), None)
    if not m or pick not in (None, 0, 1, 2, 3) or isinstance(pick, bool):
        return JSONResponse(status_code=400, content={"error": "Unknown question or option"})
    m["pick"] = pick
    await users.off_loop(docstore.save, users.user_id(), "mcq", {"items": items})
    return {"status": "success"}


@router.delete("/prepare/mcq")
def clear_mcqs():
    docstore.save(users.user_id(), "mcq", {"items": []})
    return {"items": []}
