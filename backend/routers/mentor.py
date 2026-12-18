"""The Mentor: a tutor that sees the Prep Studio bank and the Copilot chat, streamed word by word."""

import logging
import re
from typing import Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

import allowance
import users
from ai import utils as llm
from state import about_me_store, candidate_context, chat_store, qa_cache, who

logger = logging.getLogger("vettly.mentor")
router = APIRouter()


class MentorRequest(BaseModel):
    message: str
    history: list[dict] = []  # Mentor's own conversation [{role, content}]
    focus: Optional[dict] = None  # Copilot answer pinned via "Ask Doubt": {question, answer, detail}
    language: str = "english"  # "english" | "hinglish" — the language pill on the Mentor panel


@router.post("/api/mentor")
async def api_mentor(req: MentorRequest):
    """Deep-dive tutor: '@N' points at Prep Studio question N; a pinned Copilot answer rides along as focus."""
    message = req.message.strip()
    if not message:
        return JSONResponse(status_code=400, content={"error": "Message is required"})

    entries = await users.off_loop(qa_cache.get_all)
    background = await users.off_loop(candidate_context)
    about_me_ctx = await users.off_loop(about_me_store.get_intro_context)
    history = await users.off_loop(chat_store.get_history)
    if about_me_ctx:
        background += f"\n\n=== PERSONAL INFO ===\n{about_me_ctx}"

    bank = "\n\n".join(
        f"Q{i}. [{e.get('category', 'GENERAL')}] {e['question']}\nModel answer: {e['answer']}"
        for i, e in enumerate(entries, 1)
    )
    copilot_chat = "\n\n".join(
        f"{'INTERVIEWER' if m.get('role') == 'user' else 'COPILOT'}: {m.get('content', '')}" for m in history
    )[-40000:]  # the newest ~40K chars: a pinned answer rides along in full anyway, and a long chapter used to add
    # ~20K tokens to every Mentor message (slower first word, and the free tier's tokens-per-minute run out sooner)

    reply_language = (
        "natural Hinglish (Hindi in Roman script mixed with English technical terms, the way Indian engineers talk)"
        if req.language.lower() == "hinglish"
        else "clear, simple English"
    )

    # Long context first, instructions last: Gemini follows rules that sit after the material far more reliably
    system_prompt = f"""You are Mentor — {who()}'s personal interview coach inside Vettly, their interview-prep studio.
Your job: help them deeply understand the questions and answers they are preparing, so they can explain them confidently in their own words.

Below is their background, every Prep Studio question (numbered Q1, Q2, … — "@3" or "@Q3" means Q3), and the full Live Copilot chat, where they play the interviewer and the copilot answers as them.

═══ CANDIDATE BACKGROUND ═══
{background}

═══ PREP STUDIO QUESTION BANK ═══
{bank or "(no questions generated yet)"}

═══ LIVE COPILOT CHAT (they asked as the interviewer; COPILOT answered as them) ═══
{copilot_chat or "(empty)"}

═══ HOW TO REPLY ═══
- LANGUAGE: reply ONLY in {reply_language}. They chose it with a toggle — follow it even when their message or earlier replies are in another language.
- Open with the direct answer in one or two lines, then go only as deep as the question needs.
- Teach, don't lecture: explain the "why", use one simple analogy or concrete example — ideally from their own projects in the background.
- Clean Markdown: short paragraphs, **bold** key terms, bullet or numbered lists, `inline code`, fenced code blocks for code, a small table only when comparing options, ### headings only for long answers. No preamble, no filler.
- Whatever they point at (a Prep question or a pinned Copilot answer) is attached right above their message — ground your reply in it. If they point at nothing, they are continuing the current topic.
- When it helps in the interview, end with a short **Say it like this:** line they could speak, or 2-3 likely follow-up questions.
- If a model answer has a weak spot or a factual error, say so plainly and give the fix.
- Never invent experience, projects, or numbers that are not in their background."""

    # Attach exactly what the user points at right next to their message
    pointed = []
    for n in dict.fromkeys(int(x) for x in re.findall(r"@[Qq]?(\d+)", message)):
        if 1 <= n <= len(entries):
            e = entries[n - 1]
            pointed.append(
                f"[Q{n} · {e.get('category', 'GENERAL')}]\nQuestion: {e['question']}\nModel answer: {e['answer']}"
            )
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
        sent = False
        if llm._usable("GEMINI_API_KEY") and not (allowance.own_custom.get() or {}).get(
            "first"
        ):  # their own provider first, when they asked
            try:
                async for chunk in llm.stream_gemini_chat(
                    system_prompt, req.history[-40:] + [{"role": "user", "content": user_turn}]
                ):
                    sent = True
                    yield chunk
                if sent:
                    return
            except Exception as e:
                logger.warning(f"Mentor Gemini stream failed ({type(e).__name__}); falling back")
                if sent:
                    yield "\n\n*The answer was cut off. Send it again in a moment.*"
                    return
        try:  # no Gemini key, or Gemini failed before writing: Groq, Claude or OpenAI answers in one piece
            yield await llm.generate_multi_provider_completion(
                system_prompt, user_turn, history=req.history[-20:], max_tokens=1500
            )
        except Exception as e:
            logger.error(f"Mentor error: {e}")
            yield f"\n\n*Mentor couldn't reach any AI provider ({e}).*"

    # "identity" tells the gzip layer to leave this alone, so the answer still arrives word by word
    return StreamingResponse(
        stream(),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Encoding": "identity", "Cache-Control": "no-cache"},
    )
