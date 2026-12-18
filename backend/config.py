"""
Vettly Configuration Module
Loads settings from environment variables and provides multi-provider LLM defaults
(Anthropic Claude, Google Gemini, OpenAI, and Groq).
"""

import contextvars
import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env file from the backend directory
BACKEND_DIR = Path(__file__).parent
load_dotenv(BACKEND_DIR / ".env")


# ─── API Keys (Multi-Provider Support) ───────────────────────
# The four AI keys are looked up per request (see __getattr__ below): a user who saved their own key gets it here.
# The server's own keys can be a pool, comma separated (GEMINI_API_KEY=key1,key2,key3): free tiers from several
# accounts. The router walks the slots: Gemini 1, Groq 1, Gemini 2, Groq 2, ... (ai/utils.py). Everything else uses slot 1.
_SERVER_KEYS = {
    n: [k.strip() for k in os.getenv(n, "").split(",") if k.strip()]
    for n in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY")
}
pool_slot: contextvars.ContextVar = contextvars.ContextVar("vettly_pool_slot", default=0)


def pool_size() -> int:
    """How many slots the router walks: 1 on a user's own keys, else the longest server pool."""
    from allowance import own_keys

    return 1 if own_keys.get() is not None else max(1, *(len(v) for v in _SERVER_KEYS.values()))


def __getattr__(name):
    if name in _SERVER_KEYS:
        from allowance import own_keys

        mine = own_keys.get()
        if mine is not None:
            return mine[name]
        keys, i = _SERVER_KEYS[name], pool_slot.get()
        return keys[i] if i < len(keys) else ""  # a shorter pool just sits that slot out
    raise AttributeError(name)


GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")

# ─── Server Settings ─────────────────────────────────────────
HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8766"))


# ─── LLM Settings ────────────────────────────────────────────
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest")
# Defaults that work on the Gemini free tier (Pro models have no free quota); set the env vars to use Pro on a paid key
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_FAST_MODEL = os.getenv("GEMINI_FAST_MODEL", "gemini-3.1-flash-lite")
# Mentor bot: a flash model by default; on a paid key, "gemini-pro-latest" tracks the newest Pro release
GEMINI_BOT_MODEL = os.getenv("GEMINI_BOT_MODEL", "gemini-3.6-flash")
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

ANSWER_MAX_TOKENS = int(os.getenv("ANSWER_MAX_TOKENS", "350"))


# ─── Accounts & Storage (hosted, multi-user) ─────────────────
# Clerk sign-in. The Clerk integration on Vercel sets the NEXT_PUBLIC_ name; either works. Unset = single-user local mode.
CLERK_PUBLISHABLE_KEY = os.getenv("CLERK_PUBLISHABLE_KEY") or os.getenv("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY", "")
# Optional: the origins allowed to request tokens (e.g. https://vettly.app), comma separated
CLERK_AUTHORIZED_PARTIES = [o.strip() for o in os.getenv("CLERK_AUTHORIZED_PARTIES", "").split(",") if o.strip()]
# Postgres from the Neon integration. Unset = JSON files in context_store/
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL", "")
ON_VERCEL = bool(os.getenv("VERCEL"))
# A public deployment: without Clerk keys it refuses requests instead of sharing the single local profile
HOSTED = ON_VERCEL or os.getenv("HOSTED", "").strip().lower() in ("1", "true", "yes")

# ─── File Paths ──────────────────────────────────────────────
UPLOADS_DIR = BACKEND_DIR / "uploads"
CONTEXT_STORE_DIR = BACKEND_DIR / "context_store"

# Create directories if they don't exist (safe on read-only serverless filesystems)
for directory in [UPLOADS_DIR, CONTEXT_STORE_DIR]:
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def get_active_llm_provider() -> str:
    """The provider the router tries first: Gemini, Groq, Claude, then OpenAI, whichever has a key."""
    for name, provider in (
        ("GEMINI_API_KEY", "gemini"),
        ("GROQ_API_KEY", "groq"),
        ("ANTHROPIC_API_KEY", "claude"),
        ("OPENAI_API_KEY", "openai"),
    ):
        key = __getattr__(name)
        if key and not key.startswith("your_"):
            return provider
    return "unconfigured"


def validate_config():
    """Check that at least one LLM API key is configured."""
    errors = []
    if get_active_llm_provider() == "unconfigured":
        errors.append(
            "No LLM API key configured. Set ANTHROPIC_API_KEY (Claude), "
            "GEMINI_API_KEY (Google AI Studio), or GROQ_API_KEY in backend/.env"
        )
    return errors
