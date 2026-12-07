"""
Q&A Cache: the Prep Studio question bank, one list of question and answer pairs per user.
"""

import logging
from datetime import datetime
from typing import Optional

import docstore
import users

logger = logging.getLogger("vettly.context.qa_cache")


class QACache:
    """Each entry: question, answer, category, keywords, difficulty, score, validated_at (and subject, user_rating)."""

    def __init__(self, user: Optional[str] = None):
        self._user = user or users.user_id()
        self._entries: list[dict] = []
        self.load()

    def load(self) -> None:
        """Load this user's prepared Q&A pairs."""
        self._entries = docstore.load(self._user, "qa_cache", {}).get("entries", [])

    def save(self) -> None:
        """Persist this user's prepared Q&A pairs."""
        docstore.save(
            self._user,
            "qa_cache",
            {
                "entries": self._entries,
                "last_updated": datetime.now().isoformat(),
                "total_entries": len(self._entries),
            },
        )

    def add_entry(
        self,
        question: str,
        answer: str,
        category: str = "GENERAL",
        keywords: list[str] = None,
        difficulty: str = "medium",
        score: float = 0.0,
        iterations: int = 0,
    ) -> None:
        """Add a validated Q&A pair to the cache."""
        entry = {
            "question": question,
            "answer": answer,
            "category": category,
            "keywords": keywords or [],
            "difficulty": difficulty,
            "score": score,
            "iterations": iterations,
            "validated_at": datetime.now().isoformat(),
        }

        # Replace if same question exists
        self._entries = [e for e in self._entries if e["question"].strip().lower() != question.strip().lower()]
        self._entries.append(entry)

    def get_all(self) -> list[dict]:
        """Get all cached Q&A pairs."""
        return self._entries

    def update_entry(self, index: int, **kwargs) -> None:
        """Update fields of a specific Q&A entry by index.

        Supports updating: answer, user_rating, score, etc.
        """
        if 0 <= index < len(self._entries):
            self._entries[index].update(kwargs)
            self._entries[index]["last_modified"] = datetime.now().isoformat()
            logger.info(f"Updated Q&A #{index}: {list(kwargs.keys())}")
        else:
            logger.warning(f"Invalid Q&A index: {index}")

    def get_stats(self) -> dict:
        """Get statistics about the cached Q&A pairs."""
        if not self._entries:
            return {"total": 0}

        categories = {}
        total_score = 0
        for entry in self._entries:
            cat = entry.get("category", "UNKNOWN")
            categories[cat] = categories.get(cat, 0) + 1
            total_score += entry.get("score", 0)

        return {
            "total": len(self._entries),
            "avg_score": round(total_score / len(self._entries), 1) if self._entries else 0,
            "categories": categories,
        }
