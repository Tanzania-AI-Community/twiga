"""Separate teacher-facing follow-ups from printable lesson plan content.

A generated lesson plan can end with a conversational remark addressed to the
teacher, for example "Would you like for this to be simpler?". Such remarks
belong in the WhatsApp chat, not in the printable lesson plan PDF (Issue #373).

Only trailing remarks are considered, and only when they clearly address the
teacher (English or Swahili). Questions aimed at students, such as
"Would you like to try this at home?" or "Je, ungependa kujaribu?", stay in
the lesson.
"""

from __future__ import annotations

import re
from typing import Any

FOLLOW_UP_FIELDS = (
    "teacher_follow_up",
    "follow_up",
    "teacher_followup",
    "followup",
)

_MAX_FOLLOW_UP_CHARS = 400

# Phrases in which the assistant addresses the teacher about the lesson plan.
_TEACHER_OFFER = (
    r"(?:"
    # English
    r"would you like me to\b"
    r"|would you like to (?:make|adjust|adapt|change|modify|simplif|shorten|translate|have me)\w*\b"
    r"|would you like (?:me to )?(?:make|adjust|adapt|change|modify|simplif|shorten|translate|prepare|create|generate|add|explain)\w*\b"
    r"|would you like (?:for )?(?:this|it|the (?:lesson|plan|lesson plan))\b[^.?!\n]*\b(?:simpler|simplified|shorter|adjusted|adapted|changed|modified|different|translated|in swahili|in english)"
    r"|do you want me to\b"
    r"|do you want to (?:make|adjust|adapt|change|modify|simplif|shorten|translate)\w*\b"
    r"|do you want (?:for )?(?:this|it|the (?:lesson|plan|lesson plan))\b[^.?!\n]*\b(?:simpler|simplified|shorter|adjusted|adapted|changed|modified|different|translated)"
    r"|should i\b|shall i\b|can i (?:help|make|adjust|adapt|change|simplify|prepare|create)\b"
    r"|would you prefer\b|do you prefer\b"
    r"|let me know if\b|feel free to (?:ask|let me know|tell me)\b"
    r"|if you(?:'d| would) like (?:me )?to\b|if you want (?:me )?to\b"
    r"|is there anything (?:else )?(?:you would like|you'd like|you want)\b"
    r"|would you like any (?:changes|adjustments|modifications)\b"
    # Swahili
    r"|(?:je[,]?\s+)?ungependa ni\w*"
    r"|(?:je[,]?\s+)?unataka ni\w*"
    r"|nikusaidie\b|nifanye\b|nibadilishe\b|nirahisishe\b"
    r"|nijulishe\b|niambie (?:kama|ikiwa)\b"
    r"|kama ungependa\b|ikiwa ungependa\b"
    r")"
)

# A sentence that gives learners something to do is lesson content, even if it
# contains a question such as "Would you like to...".
_STUDENT_CONTEXT = re.compile(
    r"\b(?:students?|learners?|pupils?|class|pairs?|groups?|wanafunzi|mwanafunzi|"
    r"wanafunzi|jozi|vikundi|darasa|ask|asks|asked|invite|uliza|waulize|waalike)\b",
    re.IGNORECASE,
)

_MARKDOWN_PREFIX = re.compile(r"^[\s>*_\-•]+")

_TEACHER_OFFER_RE = re.compile(r"^" + _TEACHER_OFFER, re.IGNORECASE)


def is_teacher_follow_up(text: str) -> bool:
    """Return True when a trailing remark is addressed to the teacher."""
    cleaned = _MARKDOWN_PREFIX.sub("", text or "").strip()
    if not cleaned or len(cleaned) > _MAX_FOLLOW_UP_CHARS:
        return False
    if _STUDENT_CONTEXT.search(cleaned):
        return False
    return _TEACHER_OFFER_RE.search(cleaned) is not None


def split_trailing_follow_up(text: str) -> tuple[str, str | None]:
    """Split trailing teacher-facing remarks off the end of a text.

    Returns the remaining text and the removed remarks joined by blank lines,
    or ``None`` when nothing was removed.
    """
    if not isinstance(text, str) or not text.strip():
        return text, None

    remaining = text.rstrip()
    removed: list[str] = []
    while remaining:
        head, tail = _split_last_paragraph_or_sentence(remaining)
        if not is_teacher_follow_up(tail):
            break
        removed.insert(0, tail.strip())
        remaining = head.rstrip()

    if not removed:
        return text, None
    return remaining, "\n\n".join(removed)


def _split_last_paragraph_or_sentence(text: str) -> tuple[str, str]:
    paragraphs = re.split(r"\n\s*\n", text)
    if len(paragraphs) > 1:
        return "\n\n".join(paragraphs[:-1]), paragraphs[-1]

    lines = text.split("\n")
    if len(lines) > 1:
        return "\n".join(lines[:-1]), lines[-1]

    # Single line: peel off the last sentence.
    boundaries = [
        m.end() for m in re.finditer(r"[.!?]\s+", text) if text[m.end() :].strip()
    ]
    if boundaries:
        cut = boundaries[-1]
        return text[:cut], text[cut:]
    return "", text


def separate_teacher_follow_ups(
    plan: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Return a copy of the plan without teacher follow-ups, plus the follow-ups.

    Explicit follow-up fields are removed first. Then trailing teacher-facing
    remarks are removed from the end of the homework list and from the end of
    the last lesson flow section, which is where a closing remark ends up.
    """
    cleaned: dict[str, Any] = dict(plan)
    follow_ups: list[str] = []

    for field in FOLLOW_UP_FIELDS:
        value = cleaned.pop(field, None)
        if isinstance(value, str) and value.strip():
            follow_ups.append(value.strip())
        elif isinstance(value, list):
            follow_ups.extend(
                item.strip() for item in value if isinstance(item, str) and item.strip()
            )

    homework = cleaned.get("homework")
    if isinstance(homework, list) and homework:
        new_homework = list(homework)
        trailing: list[str] = []
        while new_homework and isinstance(new_homework[-1], str):
            rest, follow_up = split_trailing_follow_up(new_homework[-1])
            if follow_up is None:
                break
            trailing.insert(0, follow_up)
            if rest.strip():
                new_homework[-1] = rest
                break
            new_homework.pop()
        if trailing:
            cleaned["homework"] = new_homework
            follow_ups.extend(trailing)

    lesson_flow = cleaned.get("lesson_flow")
    if isinstance(lesson_flow, list) and lesson_flow:
        new_flow = list(lesson_flow)
        last_index = len(new_flow) - 1
        section = new_flow[last_index]
        if isinstance(section, dict) and isinstance(section.get("activities"), list):
            activities = list(section["activities"])
            trailing = []
            while activities:
                last = activities[-1]
                if isinstance(last, str):
                    rest, follow_up = split_trailing_follow_up(last)
                    if follow_up is None:
                        break
                    trailing.insert(0, follow_up)
                    if rest.strip():
                        activities[-1] = rest
                        break
                    activities.pop()
                    continue
                if isinstance(last, dict) and not (
                    str(last.get("type") or "").strip().lower() == "exercise"
                ):
                    key = "content" if last.get("content") else "prompt"
                    value = last.get(key)
                    if not isinstance(value, str):
                        break
                    rest, follow_up = split_trailing_follow_up(value)
                    if follow_up is None:
                        break
                    trailing.insert(0, follow_up)
                    if rest.strip():
                        activities[-1] = {**last, key: rest}
                        break
                    activities.pop()
                    continue
                break
            if trailing:
                new_flow[last_index] = {**section, "activities": activities}
                cleaned["lesson_flow"] = new_flow
                follow_ups.extend(trailing)

    return cleaned, follow_ups


def extract_teacher_follow_up_from_reply(
    reply: str | None, plan_texts: tuple[str, ...] = ()
) -> str | None:
    """Return the teacher-facing follow-up in the assistant's final reply.

    The reply is ignored when it is empty, repeats the lesson plan itself, or
    does not address the teacher with a follow-up.
    """
    if not isinstance(reply, str) or not reply.strip():
        return None
    stripped = reply.strip()
    if stripped.startswith("{") or stripped.startswith("```"):
        return None

    normalized = _normalize(stripped)
    for plan_text in plan_texts:
        plan_normalized = _normalize(plan_text)
        if plan_normalized and plan_normalized in normalized:
            # The reply repeats the lesson; only look at what follows it.
            index = normalized.find(plan_normalized)
            tail = normalized[index + len(plan_normalized) :].strip()
            return tail if tail and is_teacher_follow_up(tail) else None

    if _looks_like_lesson_plan(stripped):
        _, follow_up = split_trailing_follow_up(stripped)
        return follow_up

    return stripped if is_teacher_follow_up(stripped) else None


def _looks_like_lesson_plan(text: str) -> bool:
    lowered = text.lower()
    return "lesson flow" in lowered or "learning objectives" in lowered


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()
