"""Verify textbook coverage before generating a lesson plan (Issue #372).

Provides deterministic, traceable coverage verification over the textbook chunks
retrieved for a class so Twiga does not generate lesson plans on topics absent
from (or only tangentially mentioned in) the selected class's assigned books.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from app.database.models import Chunk

_WORD_RE = re.compile(r"[a-z0-9]+")

# Generic words in lesson titles/topics that should not count as topic evidence.
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "basic",
        "basics",
        "be",
        "by",
        "chapter",
        "class",
        "concept",
        "concepts",
        "for",
        "form",
        "from",
        "in",
        "intro",
        "introduction",
        "is",
        "law",
        "laws",
        "lesson",
        "of",
        "on",
        "or",
        "overview",
        "part",
        "plan",
        "practice",
        "principles",
        "review",
        "rules",
        "section",
        "study",
        "subtopic",
        "the",
        "to",
        "topic",
        "unit",
        "using",
        "with",
    }
)


class CoverageStatus(StrEnum):
    SUPPORTED = "supported"
    PARTIAL = "partial"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class CoverageAssessment:
    status: CoverageStatus
    topic: str
    class_id: int
    resource_ids: tuple[int, ...]
    search_query: str
    retrieved_chunk_ids: tuple[int, ...]
    matched_chunk_ids: tuple[int, ...]
    verified_sections: tuple[str, ...]
    reason: str


def _normalize_token(token: str) -> str:
    """Lightly normalize English plural/suffix variations for topic matching."""
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("es") and not token.endswith(("ses", "xes")):
        return (
            token[:-1] if token.endswith(("tes", "les", "nes", "res")) else token[:-2]
        )
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def extract_topic_terms(text: str) -> tuple[str, ...]:
    """Return distinct normalized content terms from a topic string."""
    raw_tokens = _WORD_RE.findall((text or "").lower())
    meaningful = [
        _normalize_token(tok)
        for tok in raw_tokens
        if len(tok) >= 2 and tok not in _STOP_WORDS
    ]
    if not meaningful:
        meaningful = [_normalize_token(tok) for tok in raw_tokens if len(tok) >= 2]
    return tuple(dict.fromkeys(meaningful))


def _normalized_tokens(text: str) -> list[str]:
    return [_normalize_token(tok) for tok in _WORD_RE.findall((text or "").lower())]


def build_coverage_query(topic: str, lesson_title: str | None = None) -> str:
    """Build a consistent retrieval query from the topic and optional lesson title."""
    clean_topic = (topic or "").strip()
    clean_title = (lesson_title or "").strip()
    if not clean_title:
        return clean_topic

    topic_terms = set(extract_topic_terms(clean_topic))
    title_terms = [t for t in extract_topic_terms(clean_title) if t not in topic_terms]
    if not title_terms:
        return clean_topic
    return f"{clean_topic} ({clean_title})"


def assess_topic_coverage(
    topic: str,
    chunks: list[Chunk],
    *,
    class_id: int,
    resource_ids: list[int],
    search_query: str,
) -> CoverageAssessment:
    """Assess whether retrieved textbook chunks substantively cover the topic.

    Rules:
    - UNSUPPORTED: no chunks were retrieved, or no chunk mentions any core
      topic term.
    - SUPPORTED: either a retrieved chunk's section title matches all core
      topic terms, OR at least two chunks substantively cover the core topic
      terms, OR a single chunk contains repeated substantive discussion
      (>= 2 mentions of every core topic term).
    - PARTIAL: only a single passing mention or partial term overlap was
      found without dedicated section coverage.
    """
    retrieved_ids = tuple(chunk.id for chunk in chunks if chunk.id is not None)
    verified_sections = tuple(
        dict.fromkeys(
            chunk.top_level_section_title.strip()
            for chunk in chunks
            if chunk.top_level_section_title and chunk.top_level_section_title.strip()
        )
    )

    if not chunks:
        return CoverageAssessment(
            status=CoverageStatus.UNSUPPORTED,
            topic=topic,
            class_id=class_id,
            resource_ids=tuple(resource_ids),
            search_query=search_query,
            retrieved_chunk_ids=retrieved_ids,
            matched_chunk_ids=(),
            verified_sections=verified_sections,
            reason=(
                "No textbook passages were retrieved for this topic in the "
                "selected class's assigned resources."
            ),
        )

    terms = extract_topic_terms(topic)
    if not terms:
        return CoverageAssessment(
            status=CoverageStatus.UNSUPPORTED,
            topic=topic,
            class_id=class_id,
            resource_ids=tuple(resource_ids),
            search_query=search_query,
            retrieved_chunk_ids=retrieved_ids,
            matched_chunk_ids=(),
            verified_sections=verified_sections,
            reason="Topic does not contain identifiable subject terms.",
        )

    term_set = set(terms)
    section_matched_ids: list[int] = []
    full_content_matched_ids: list[int] = []
    substantive_single_chunk_ids: list[int] = []
    any_matched_ids: list[int] = []

    for chunk in chunks:
        chunk_id = chunk.id
        section_tokens = set(_normalized_tokens(chunk.top_level_section_title or ""))
        content_tokens = _normalized_tokens(chunk.content or "")
        content_token_set = set(content_tokens)
        combined_set = section_tokens | content_token_set

        if not (combined_set & term_set):
            continue

        if chunk_id is not None:
            any_matched_ids.append(chunk_id)

        if term_set.issubset(section_tokens):
            if chunk_id is not None:
                section_matched_ids.append(chunk_id)

        if term_set.issubset(combined_set):
            if chunk_id is not None:
                full_content_matched_ids.append(chunk_id)
            min_occurrences = min(content_tokens.count(term) for term in terms)
            if min_occurrences >= 2:
                if chunk_id is not None:
                    substantive_single_chunk_ids.append(chunk_id)

    if not any_matched_ids:
        return CoverageAssessment(
            status=CoverageStatus.UNSUPPORTED,
            topic=topic,
            class_id=class_id,
            resource_ids=tuple(resource_ids),
            search_query=search_query,
            retrieved_chunk_ids=retrieved_ids,
            matched_chunk_ids=(),
            verified_sections=verified_sections,
            reason=(
                f"Retrieved textbook passages for class {class_id} do not cover "
                f"'{topic}'."
            ),
        )

    if (
        section_matched_ids
        or len(full_content_matched_ids) >= 2
        or substantive_single_chunk_ids
    ):
        evidence_ids = tuple(
            dict.fromkeys(
                section_matched_ids
                + full_content_matched_ids
                + substantive_single_chunk_ids
            )
        )
        return CoverageAssessment(
            status=CoverageStatus.SUPPORTED,
            topic=topic,
            class_id=class_id,
            resource_ids=tuple(resource_ids),
            search_query=search_query,
            retrieved_chunk_ids=retrieved_ids,
            matched_chunk_ids=evidence_ids,
            verified_sections=verified_sections,
            reason="Substantive textbook coverage verified.",
        )

    return CoverageAssessment(
        status=CoverageStatus.PARTIAL,
        topic=topic,
        class_id=class_id,
        resource_ids=tuple(resource_ids),
        search_query=search_query,
        retrieved_chunk_ids=retrieved_ids,
        matched_chunk_ids=tuple(dict.fromkeys(any_matched_ids)),
        verified_sections=verified_sections,
        reason=(
            f"Only a brief or tangential mention related to '{topic}' was found "
            f"in the retrieved passages for class {class_id}, which is not "
            "sufficient for a full lesson plan."
        ),
    )
