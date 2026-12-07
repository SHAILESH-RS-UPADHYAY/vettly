"""The stores and services the routers share, and what the AI is told about the candidate.

Stores that hold someone's data are PerUser: each request sees only the signed-in user's own copy.
"""

from ai.answer_validator import AnswerValidator
from ai.context_engine import ContextEngine
from ai.qa_generator import QAGenerator
from context.github_scraper import GitHubScraper
from context.qa_cache import QACache
from context.resume_parser import ResumeParser
from stores import AboutMeStore, ChatHistoryStore, HistoryStore, ProfileStore, RecycleBinStore
from users import PerUser

# per user
context_engine = PerUser(ContextEngine)
qa_cache = PerUser(QACache)
profile_store = PerUser(ProfileStore)
history_store = PerUser(HistoryStore)
about_me_store = PerUser(AboutMeStore)
chat_store = PerUser(ChatHistoryStore)
recycle_bin_store = PerUser(RecycleBinStore)

# stateless, shared by everyone
resume_parser = ResumeParser()
github_scraper = GitHubScraper()
qa_generator = QAGenerator()
answer_validator = AnswerValidator()


def profile_context() -> str:
    """The candidate's onboarding answers as a short context block, so Prep and Copilot work with no resume at all."""
    prof = profile_store.get()
    rows = [(k, (prof.get(k) or "").strip()) for k in ("name", "field", "role", "level")]
    rows = [f"{k.title()}: {v}" for k, v in rows if v]
    if prof.get("subjects"):
        rows.append("Subjects they are practising: " + ", ".join(prof["subjects"]))
    if len(prof.get("roles") or []) > 1:  # several target roles: say so, so questions spread across them
        rows = [
            r if not r.startswith("Role: ") else f"Target roles (prepare for any of these): {'; '.join(prof['roles'])}"
            for r in rows
        ]
    return (
        (
            "=== CANDIDATE PROFILE ===\n"
            + "\n".join(rows)
            + "\n(No resume uploaded: keep examples general and true to this field and level, never invent employers or projects.)"
        )
        if rows
        else ""
    )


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
