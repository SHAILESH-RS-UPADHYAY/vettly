"""Live Copilot routes: answers in the candidate's voice, the chapters of the register, and their history."""

import logging
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

import allowance
import users
from ai import utils as llm
from state import about_me_store, candidate_context, chat_store, context_engine, recycle_bin_store, who

logger = logging.getLogger("vettly.copilot")
router = APIRouter()


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=8000)
    history: list[dict] = []  # [{role: "user"/"assistant", content: "..."}]
    chat_id: Optional[str] = None  # the register chapter this message belongs to
    think_ms: Optional[int] = Field(None, ge=0, le=1000 * 60 * 60)  # the practice stopwatch, if it was running
    stream: bool = False  # the page asks for the answer word by word; older callers still get JSON


@router.post("/api/chat")
async def api_chat(req: ChatRequest):
    """One answer in the candidate's own voice, kept in the open chapter. `stream` sends it word by word."""
    try:
        full_context = await users.off_loop(candidate_context)

        # the chapter on screen is the one written in, even if another device opened a different one
        if req.chat_id and req.chat_id != (await users.off_loop(chat_store.chapters))["open"]:
            await users.off_loop(chat_store.open_chapter, req.chat_id)
        started = time.monotonic()
        await users.off_loop(chat_store.add_message, "user", req.message, think_ms=req.think_ms)

        # Include about-me data in context
        about_me_ctx = await users.off_loop(about_me_store.get_intro_context)
        if about_me_ctx:
            full_context += f"\n\n=== PERSONAL INFO ===\n{about_me_ctx}"

        # Enhanced learning detection — broader trigger categories
        user_msg = req.message.strip()
        lower_msg = user_msg.lower()

        learning_triggers = [
            # Direct instruction triggers
            "remember",
            "always",
            "never",
            "rule",
            "instruction",
            "preference",
            "should answer",
            "should not",
            "don't mention",
            "stop saying",
            # Language/style triggers
            "answer in hinglish",
            "answer in english",
            "speak in",
            "use hinglish",
            "more casual",
            "more formal",
            "shorter answers",
            "longer answers",
            # Correction triggers
            "that's wrong",
            "correct this",
            "actually it's",
            "the right answer is",
            "change the way",
            "improve how",
            "fix the",
            # Project/fact triggers
            "my project",
            "i actually",
            "i worked on",
            "the tech stack is",
            "i used",
            "we built",
            "my role was",
        ]

        if any(trigger in lower_msg for trigger in learning_triggers):
            timestamp_key = f"CHAT_LEARNED_{int(time.time())}"
            await users.off_loop(
                context_engine.add_custom_context, timestamp_key, f"User Instruction from Chat: {user_msg}"
            )
            logger.info(f"Saved chat preference [{timestamp_key}]: '{user_msg[:60]}...'")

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
   - Speak with the concrete details, real numbers and tools from your background. Never invent any.
5. FORMATTING CRITICAL: Do NOT output raw asterisks (*) or (**) for bullets or bolding. Use clean plain text, bullet dots (•), or numbered lists (1., 2., 3.) without asterisks.
6. CRITICAL: The candidate's GitHub repositories and entire codebases HAVE ALREADY BEEN EXTRACTED and provided to you in the CANDIDATE BACKGROUND section above. If the user asks about their GitHub repos or codebase, DO NOT claim you cannot access external links. Instead, confidently read the provided context and list the repos/code you see.

═══ USER TRAINING & CORRECTIONS ═══
If the user specifies an instruction, preference, correction, or rule about how you should answer, behave, or speak (e.g., "remember to say X", "don't mention Y", "make answers shorter", "focus on Z"):
1. Acknowledge it clearly: "Got it, I've updated my studio behavior. [explain what was saved]."
2. Confirm that it has been saved to your permanent context.
3. Explain that Vettly will now follow this rule in all future practice and prep sessions."""

        if req.stream:
            store = chat_store.instance()  # this request's own chapter store, held for when the answer has finished
            past = req.history[-20:]
            if (
                past
                and past[-1].get("role") == "user"
                and (past[-1].get("content") or "").strip() == req.message.strip()
            ):
                past = past[:-1]  # the page sends the new question in the history too

            async def stream():
                parts: list[str] = []
                try:
                    if llm._usable("GEMINI_API_KEY") and not (allowance.own_custom.get() or {}).get("first"):
                        try:
                            async for chunk in llm.stream_gemini_chat(
                                system_prompt, past + [{"role": "user", "content": req.message}]
                            ):
                                parts.append(chunk)
                                yield chunk
                        except Exception as e:
                            logger.warning(f"Copilot Gemini stream failed ({type(e).__name__}); falling back")
                    if not parts:  # no Gemini key, or it failed before writing: the router answers in one piece
                        text = await llm.generate_multi_provider_completion(
                            system_prompt=system_prompt,
                            user_prompt=req.message,
                            history=past,
                            max_tokens=1000,
                            temperature=0.7,
                        )
                        parts.append(text)
                        yield text
                except Exception as e:
                    logger.error(f"Chat error: {e}")
                    if not parts:
                        yield f"Error: {e}"
                        return
                finally:
                    # ponytail: this last save stays on the loop (one short write), because a reader who left cancels
                    # anything awaited here and the answer would be lost
                    if parts:  # whatever was written is kept, even if the reader left mid-answer
                        store.add_message("assistant", "".join(parts), ms=int((time.monotonic() - started) * 1000))

            return StreamingResponse(
                stream(),
                media_type="text/plain; charset=utf-8",
                headers={"Content-Encoding": "identity", "Cache-Control": "no-cache"},
            )

        reply_text = await llm.generate_multi_provider_completion(
            system_prompt=system_prompt,
            user_prompt=req.message,
            history=req.history,
            max_tokens=1000,
            temperature=0.7,
        )

        # Update backend store with assistant reply
        await users.off_loop(
            chat_store.add_message, "assistant", reply_text, ms=int((time.monotonic() - started) * 1000)
        )

        return {"response": reply_text}
    except Exception as e:
        logger.error(f"Chat error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/api/chat/history")
def get_chat_history():
    """Retrieve persistent chat history."""
    return {"history": chat_store.get_history()}


# ─── The register: chapters of the Live Copilot ───────────────


@router.get("/api/chats")
def list_chapters():
    """Every chapter (newest first) without messages, and which one is open."""
    return {**chat_store.chapters(), "stats": chat_store.stats()}


@router.post("/api/chats")
async def new_chapter(request: Request):
    """Begin a new chapter (an untouched open one is reused)."""
    data = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    chapter = await users.off_loop(chat_store.create, str(data.get("title", "") or ""))
    return {"chapter": chapter, **chat_store.chapters()}


@router.get("/api/chats/{cid}")
def read_chapter(cid: str):
    """One chapter with its notes, without opening it: the page prefetches chapters so opening one is instant."""
    ch = chat_store.full(cid)
    return ch if ch else JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})


@router.post("/api/chats/{cid}/open")
def open_chapter(cid: str):
    ch = chat_store.open_chapter(cid)
    return ch if ch else JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})


@router.patch("/api/chats/{cid}")
async def update_chapter(cid: str, request: Request):
    """Rename, archive / unarchive, or record time spent (elapsed_ms only ever grows)."""
    meta = await users.off_loop(chat_store.update, cid, await request.json())
    return meta if meta else JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})


@router.delete("/api/chats/{cid}")
def delete_chapter(cid: str):
    """Tear a chapter out: it waits in The Attic until restored or deleted for good."""
    ch = chat_store.remove(cid)
    if not ch:
        return JSONResponse(status_code=404, content={"error": "That chapter isn't in your register"})
    recycle_bin_store.trash_chapter(ch)
    return chat_store.chapters()


# ─── A longer walkthrough of one answer ───────────────────────


class ChatExpandRequest(BaseModel):
    question: str
    short_answer: Optional[str] = ""


@router.post("/api/chat/expand")
async def api_chat_expand(req: ChatExpandRequest):
    """A deeper walkthrough of a short answer, with a real-life example."""
    try:
        question = req.question.strip()
        if not question:
            return JSONResponse(status_code=400, content={"error": "Question is required"})

        full_context = await users.off_loop(candidate_context)
        about_me_ctx = await users.off_loop(about_me_store.get_intro_context)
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

        reply_text = await llm.generate_multi_provider_completion(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=650,
            temperature=0.7,
        )

        # Clean any stray asterisks
        reply_text = reply_text.replace("*", "")

        return {"status": "success", "detailed_answer": reply_text}
    except Exception as e:
        logger.error(f"Chat expand error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})
