"""
Humanizer: a rule-based pass over a model's answer so it reads like something a person would say.
No AI call: it drops assistant boilerplate, strips "as I explained" openers and uses contractions.
"""

import re


class Humanizer:
    """Cleans one answer at a time. Language matters only for contractions, which Hinglish text skips."""

    # Sentences that SCREAM "AI-generated"
    AI_PATTERNS = [
        r"As an AI.*?[.]",
        r"I'm an AI.*?[.]",
        r"I am an AI.*?[.]",
        r"I'm a machine.*?[.]",
        r"I am a machine.*?[.]",
        r"As a machine.*?[.]",
        r"As a language model.*?[.]",
        r"I am a language model.*?[.]",
        r"I'm a language model.*?[.]",
        r"I'm designed to.*?generate.*?[.]",
        r"I am designed to.*?generate.*?[.]",
        r"I'm indeed a machine.*?[.]",
        r"I understand your concern.*?I'm.*?AI.*?[.]",
        r"I don't have personal.*?[.]",
        r"Based on my training.*?[.]",
        r"I hope this helps.*?[.]",
        r"Please let me know.*?[.]",
        r"Feel free to.*?[.]",
    ]

    def __init__(self):
        self._language = "en"

    def set_language(self, language: str):
        """Set the output language (en, hi, hinglish)."""
        self._language = language

    def humanize(self, text: str) -> str:
        """The answer without assistant boilerplate or meta openers, with contractions in English."""
        if not text:
            return text
        text = self._strip_meta_openers(self._remove_ai_patterns(text))
        if self._language not in ("hi", "hinglish"):   # Hinglish doesn't contract the same way
            text = self._ensure_contractions(text)
        return self._strip_meta_openers(text.replace("..", ".").strip())

    def _strip_meta_openers(self, text: str) -> str:
        """Strip annoying meta-phrases like 'To expand on that', 'I explained', etc."""
        if not text:
            return text
        patterns = [
            r"^(?:To expand on that,?\s*|To elaborate on that,?\s*|To expand further,?\s*)",
            r"^(?:As I (?:previously |already )?explained(?: earlier| before)?,?\s*|I (?:previously |already )?explained (?:earlier |that |how |about )?,?\s*)",
            r"^(?:As (?:previously |already )?mentioned(?: earlier| before)?,?\s*|As stated (?:earlier|before),?\s*)",
            r"^(?:Like I (?:said|mentioned)(?: earlier| before)?,?\s*|As noted earlier,?\s*)",
            r"^(?:In my previous answer,?\s*)",
            r"^(?:Maine pehle bhi bataya tha,?\s*|Jaise maine bataya(?: tha)?,?\s*|Jaise maine kaha(?: tha)?,?\s*)",
            r"^(?:To provide more details,?\s*|To give more details,?\s*)",
        ]
        for pat in patterns:
            text = re.sub(pat, "", text, flags=re.IGNORECASE).strip()
        if text and text[0].islower():
            text = text[0].upper() + text[1:]
        return text

    def _remove_ai_patterns(self, text: str) -> str:
        """Remove sentences that sound obviously AI-generated."""
        # Failsafe: strip <think> tags
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
        
        for pattern in self.AI_PATTERNS:
            text = re.sub(pattern, "", text, flags=re.IGNORECASE)
        return text.strip()

    def _ensure_contractions(self, text: str) -> str:
        """Convert formal forms to contractions."""
        # Split by code blocks to avoid replacing inside them
        parts = re.split(r'(```.*?```|`[^`]+`)', text, flags=re.DOTALL)
        
        contractions = {
            "do not": "don't",
            "does not": "doesn't",
            "did not": "didn't",
            "was not": "wasn't",
            "were not": "weren't",
            "is not": "isn't",
            "are not": "aren't",
            "have not": "haven't",
            "has not": "hasn't",
            "had not": "hadn't",
            "will not": "won't",
            "would not": "wouldn't",
            "could not": "couldn't",
            "should not": "shouldn't",
            "can not": "can't",
            "cannot": "can't",
            "I am": "I'm",
            "I have": "I've",
            "I will": "I'll",
            "I would": "I'd",
            "it is": "it's",
            "it has": "it's",
            "that is": "that's",
            "there is": "there's",
            "we are": "we're",
            "we have": "we've",
            "they are": "they're",
            "you are": "you're",
            "let us": "let's",
        }

        for i in range(0, len(parts), 2):
            part = parts[i]
            for formal, contraction in contractions.items():
                part = part.replace(formal, contraction)
                part = part.replace(formal.capitalize(), contraction.capitalize())
            parts[i] = part

        return "".join(parts)
