"""
Q&A Generator: writes one interview question, with its answer, for a Prep Studio category, level and subject.
"""

import json
import logging
from typing import Optional

logger = logging.getLogger("vettly.ai.qa_generator")


# What each level means, for single questions and MCQs alike
DIFFICULTY_RULES = {
    "easy": "DIFFICULTY: EASY. A warm-up a fresher answers comfortably: one clear idea, a definition or a simple example. No tricks.",
    "medium": "DIFFICULTY: MEDIUM. The standard level a real interviewer asks for this role: applying the idea, not just naming it.",
    "hard": "DIFFICULTY: HARD. A demanding question: depth, trade-offs, edge cases or a multi-step scenario that separates strong candidates.",
}


class QAGenerator:
    """Interview questions tailored to the candidate's field, role, resume and projects."""

    async def generate_single_question(
        self,
        context: str,
        category: str,
        job_role: Optional[str] = None,
        company: Optional[str] = None,
        language: str = "ENGLISH",
        existing_questions: Optional[list[str]] = None,
        difficulty: str = "medium",
        subject: Optional[str] = None,
    ) -> Optional[dict]:
        """
        Generate exactly ONE question + answer for a specific category.

        Args:
            context: Full candidate context.
            category: One of BEHAVIORAL, TECHNICAL, PROJECT_DEEP_DIVE, etc.
            job_role: Target job role.
            company: Target company name.
            language: ENGLISH or HINGLISH.
            existing_questions: List of already-generated question texts.

        Returns:
            Single question dict or None if generation fails.
        """
        job_context = ""
        if job_role:
            job_context += f"TARGET JOB ROLE: {job_role}\n"
        if company:
            job_context += f"TARGET COMPANY: {company}\n"

        # Build the avoid-duplicates block
        avoid_block = ""
        if existing_questions:
            avoid_list = "\n".join(f"- {q}" for q in existing_questions[-15:])  # Last 15 to keep prompt short
            avoid_block = f"\n\nDO NOT repeat these already-generated questions:\n{avoid_list}\n"

        # Category-specific focus instructions
        category_focus = {
            "BEHAVIORAL": "Generate a BEHAVIORAL question — teamwork, conflict, leadership, failure, strengths, weaknesses, 'tell me about yourself', motivation.",
            "TECHNICAL": "Generate a TECHNICAL question based on technologies in the candidate's resume. Ask about specific tech concepts, architecture decisions, or debugging scenarios.",
            "PROJECT_DEEP_DIVE": "Generate a PROJECT_DEEP_DIVE question about a SPECIFIC project from the candidate's resume. Use the actual project name. Ask about architecture, challenges, tech choices, or tradeoffs.",
            "DSA_CODING": "Generate a DSA/CODING question — data structures, algorithms, or a coding problem appropriate for the candidate's skill level. Include a problem that requires writing code.",
            "SYSTEM_DESIGN": "Generate a SYSTEM_DESIGN question — design a system, scale a service, choose databases, design APIs. Match the candidate's experience level.",
            "SITUATIONAL": "Generate a SITUATIONAL question — 'What would you do if...' scenarios relevant to software engineering or the candidate's background.",
            "HR_CULTURE_FIT": "Generate an HR/CULTURE FIT question — salary expectations, career goals, why this company, work-life balance, management style preference, remote work.",
            "ASSIGNMENT": "Generate a question specifically about the company's ASSIGNMENT/ASSESSMENT details provided in the context. Ask about implementation decisions, code logic, or approach.",
            "GENERAL": "Generate a realistic GENERAL interview question relevant to the candidate's domain, fundamental concepts, or general problem solving.",
        }

        # any field's own category (e.g. CLINICAL_SCENARIOS for a nurse) gets a focus written from its name
        focus = category_focus.get(category) or (
            f'Generate a question in the "{category.replace("_", " ").title()}" area, written for the candidate\'s '
            "own field, target role and level as shown in the context. Use that field's real language, not software terms."
        )

        focus += "\n" + DIFFICULTY_RULES.get(difficulty, DIFFICULTY_RULES["medium"])
        if subject:
            focus += (
                f'\nSUBJECT: the question MUST test "{subject}", the way an interviewer for the role the candidate '
                "is aiming at would ask it. Stay on that subject even if it is outside their main field."
            )

        if language == "HINGLISH":
            lang_rules = """- LANGUAGE: Generate both the QUESTION and the ANSWER in authentic, casual Hinglish (Hindi written in English alphabet mixed with English technical terms).
- Make it sound like a smart professional from Delhi talking to a peer."""
        else:
            lang_rules = """- LANGUAGE: Generate the QUESTION in professional English. The ANSWER MUST be in pure, simple, and confident English ONLY. DO NOT use any Hinglish or Hindi words."""

        single_prompt = f"""You are an expert interview coach. Generate EXACTLY 1 high-probability interview question and a personalized first-person answer.

{focus}
{avoid_block}

ANSWER RULES:
- First person ("I", "my").
- FOR CONCEPT QUESTIONS ("what is X?", "how does Y work?", "difference between A and B"): Explain the concept directly and simply in 1-2 clear sentences (Google-snippet clarity). Do NOT force a project reference into the answer unless specifically asked.
- FOR EXPERIENCE / PROJECT QUESTIONS: Use actual project details from candidate context.
- Sound confident, conversational, and direct.
{lang_rules}
- Be truthful — only reference things in the candidate's context.
- Keep answers concise, 2-4 sentences max.

OUTPUT: Return ONLY a single JSON object (NOT an array):
{{"category": "{category}", "question": "...", "answer": "...", "difficulty": "{difficulty}", "keywords": ["...", "..."]}}"""

        user_prompt = f"""CANDIDATE CONTEXT:
{context[:80000]}

{job_context}

Generate exactly 1 {category} question with answer. Return ONLY a single JSON object."""

        try:
            from ai.utils import generate_multi_provider_completion

            content = await generate_multi_provider_completion(
                system_prompt=single_prompt,
                user_prompt=user_prompt,
                max_tokens=2000,
                temperature=0.85,
                json_mode=True,
            )

            # Strip markdown wrappers
            if "```json" in content:
                content = content.split("```json", 1)[1]
                content = content.split("```", 1)[0].strip()
            elif "```" in content:
                content = content.split("```", 1)[1]
                content = content.split("```", 1)[0].strip()

            # If the model returned an array, take the first item
            content = content.strip()
            if content.startswith("["):
                items = json.loads(content)
                if items:
                    result = items[0]
                else:
                    return None
            else:
                # Find JSON object
                start = content.find("{")
                end = content.rfind("}")
                if start != -1 and end != -1 and end > start:
                    content = content[start : end + 1]
                result = json.loads(content)

            if isinstance(result, dict) and result.get("question"):
                logger.info(f"Single question generated [{category}]: {result['question'][:70]}...")
                return result
            return None

        except json.JSONDecodeError as e:
            logger.warning(f"Failed to parse single question: {e}")
            return None
        except Exception as e:
            logger.error(f"Single question generation error: {e}")
            return None
