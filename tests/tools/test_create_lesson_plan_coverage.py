"""Regression tests for lesson-plan textbook coverage verification (Issue #372)."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.config import Prompt, tool_settings
from app.database.enums import ChunkType, MessageRole
from app.database.models import Chunk, Message
from app.services.messaging_service import MessagingService
from app.tools.tool_code.create_lesson_plan.coverage import (
    CoverageStatus,
    assess_topic_coverage,
    build_coverage_query,
)
from app.tools.tool_code.create_lesson_plan.main import create_lesson_plan
from app.utils.prompt_manager import prompt_manager


def _chunk(
    chunk_id: int,
    content: str,
    *,
    resource_id: int = 10,
    section: str | None = None,
) -> Chunk:
    return Chunk(
        id=chunk_id,
        resource_id=resource_id,
        chunk_type=ChunkType.text,
        content=content,
        top_level_section_title=section,
    )


def test_build_coverage_query_avoids_duplicating_topic_terms() -> None:
    assert build_coverage_query("Logarithms", "Introduction to Logarithms") == (
        "Logarithms"
    )
    assert build_coverage_query("Algebra", "Solving Linear Equations") == (
        "Algebra (Solving Linear Equations)"
    )


def test_unsupported_topic_logarithms_in_form2_returns_verified_alternatives() -> None:
    """Reported Form 2 / logarithms sequence when Form 2 chunks only cover other topics."""
    chunks = [
        _chunk(
            101,
            "Exponents represent repeated multiplication such as a^m * a^n = a^(m+n).",
            section="Exponents and Radicals",
        ),
        _chunk(
            102,
            "Algebraic expressions can be simplified by collecting like terms.",
            section="Algebra",
        ),
    ]

    assessment = assess_topic_coverage(
        "Logarithms",
        chunks,
        class_id=2,
        resource_ids=[10],
        search_query="Logarithms",
    )

    assert assessment.status is CoverageStatus.UNSUPPORTED
    assert assessment.matched_chunk_ids == ()
    assert assessment.retrieved_chunk_ids == (101, 102)
    assert assessment.verified_sections == ("Exponents and Radicals", "Algebra")


def test_partial_passing_mention_is_not_treated_as_full_coverage() -> None:
    """A single tangential mention of logarithms in an Exponents chapter is partial."""
    chunks = [
        _chunk(
            201,
            "Laws of indices simplify powers; later in Form 3 we relate powers to logarithms.",
            section="Exponents and Radicals",
        ),
        _chunk(
            202,
            "Rationalizing the denominator removes radicals from fractions.",
            section="Exponents and Radicals",
        ),
    ]

    assessment = assess_topic_coverage(
        "Logarithms",
        chunks,
        class_id=2,
        resource_ids=[10],
        search_query="Logarithms",
    )

    assert assessment.status is CoverageStatus.PARTIAL
    assert assessment.matched_chunk_ids == (201,)
    assert assessment.verified_sections == ("Exponents and Radicals",)


def test_supported_topic_with_section_or_multiple_chunks_is_verified() -> None:
    """Clearly covered topics such as Algebra (or Logarithms when present) are supported."""
    algebra_chunks = [
        _chunk(
            301,
            "An algebraic expression combines variables and constants using operations.",
            section="Algebra",
        ),
        _chunk(
            302,
            "Factoring algebraic expressions helps solve quadratic equations.",
            section="Algebra",
        ),
    ]
    algebra = assess_topic_coverage(
        "Algebra",
        algebra_chunks,
        class_id=2,
        resource_ids=[10],
        search_query="Algebra",
    )
    assert algebra.status is CoverageStatus.SUPPORTED
    assert algebra.matched_chunk_ids == (301, 302)

    # Logarithms IS accepted when the class textbook actually covers it substantively
    log_chunks = [
        _chunk(
            303,
            "The logarithm of a number is the exponent to which a base is raised. "
            "Common logarithms use base 10.",
            section="Logarithms",
        ),
    ]
    logs = assess_topic_coverage(
        "Logarithms",
        log_chunks,
        class_id=2,
        resource_ids=[10],
        search_query="Logarithms",
    )
    assert logs.status is CoverageStatus.SUPPORTED
    assert logs.matched_chunk_ids == (303,)


@pytest.mark.asyncio
async def test_create_lesson_plan_blocks_unsupported_topic_and_skips_llm() -> None:
    """Unsupported topics return a structured error with verified sections and skip LLM."""
    chunks = [
        _chunk(
            101,
            "Exponents represent repeated multiplication.",
            section="Exponents and Radicals",
        ),
        _chunk(102, "Simplifying algebraic expressions.", section="Algebra"),
    ]

    with (
        patch(
            "app.tools.tool_code.create_lesson_plan.main.db.get_class_resources",
            AsyncMock(return_value=[10]),
        ),
        patch(
            "app.tools.tool_code.create_lesson_plan.main.vector_search",
            AsyncMock(return_value=chunks),
        ) as mock_search,
        patch(
            "app.tools.tool_code.create_lesson_plan.main._call_llm_json",
            AsyncMock(),
        ) as mock_llm,
    ):
        raw_result = await create_lesson_plan(
            class_id=2,
            subject="Mathematics",
            topic="Logarithms",
            lesson_title="Introduction to Logarithms",
        )

    payload = json.loads(raw_result)
    assert payload["coverage_status"] == "unsupported"
    assert "error" in payload
    assert payload["verified_alternatives"] == ["Exponents and Radicals", "Algebra"]
    assert payload["retrieved_chunk_ids"] == [101, 102]
    mock_llm.assert_not_awaited()
    assert (
        mock_search.await_args.kwargs["n_results"]
        == tool_settings.search_knowledge_n_results
    )

    # MessagingService must not treat this coverage refusal as a deliverable PDF plan.
    tool_msg = Message(
        user_id=1,
        role=MessageRole.tool,
        tool_name="create_lesson_plan",
        content=raw_result,
    )
    assert MessagingService()._get_successful_lesson_plan([tool_msg]) is None


@pytest.mark.asyncio
async def test_create_lesson_plan_blocks_partial_coverage_and_skips_llm() -> None:
    chunks = [
        _chunk(
            201,
            "Powers and roots are studied first; logarithms come in a later form.",
            section="Exponents and Radicals",
        ),
    ]

    with (
        patch(
            "app.tools.tool_code.create_lesson_plan.main.db.get_class_resources",
            AsyncMock(return_value=[10]),
        ),
        patch(
            "app.tools.tool_code.create_lesson_plan.main.vector_search",
            AsyncMock(return_value=chunks),
        ),
        patch(
            "app.tools.tool_code.create_lesson_plan.main._call_llm_json",
            AsyncMock(),
        ) as mock_llm,
    ):
        raw_result = await create_lesson_plan(
            class_id=2,
            subject="Mathematics",
            topic="Logarithms",
            lesson_title="Laws of Logarithms",
        )

    payload = json.loads(raw_result)
    assert payload["coverage_status"] == "partial"
    assert "error" in payload
    assert payload["matched_chunk_ids"] == [201]
    mock_llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_lesson_plan_handles_missing_class_resources_cleanly() -> None:
    with (
        patch(
            "app.tools.tool_code.create_lesson_plan.main.db.get_class_resources",
            AsyncMock(return_value=None),
        ),
        patch(
            "app.tools.tool_code.create_lesson_plan.main._call_llm_json",
            AsyncMock(),
        ) as mock_llm,
    ):
        raw_result = await create_lesson_plan(
            class_id=99,
            subject="Mathematics",
            topic="Logarithms",
            lesson_title="Introduction to Logarithms",
        )

    payload = json.loads(raw_result)
    assert payload["coverage_status"] == "unsupported"
    assert "error" in payload
    mock_llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_lesson_plan_generates_when_coverage_is_supported() -> None:
    chunks = [
        _chunk(
            301,
            "Algebra uses letters to represent unknown quantities in expressions.",
            section="Algebra",
        ),
        _chunk(
            302,
            "Students simplify algebraic expressions by combining like terms.",
            section="Algebra",
        ),
    ]

    with (
        patch(
            "app.tools.tool_code.create_lesson_plan.main.db.get_class_resources",
            AsyncMock(return_value=[10]),
        ),
        patch(
            "app.tools.tool_code.create_lesson_plan.main.vector_search",
            AsyncMock(return_value=chunks),
        ) as mock_search,
        patch(
            "app.tools.tool_code.create_lesson_plan.main._call_llm_json",
            AsyncMock(
                side_effect=[
                    {
                        "learning_objectives": ["Simplify algebraic expressions"],
                        "key_concepts": ["Like terms"],
                    },
                    {
                        "materials_preparation": {
                            "materials_needed": ["Chalkboard"],
                            "teacher_preparation": ["Prepare examples"],
                        },
                        "lesson_flow": [
                            {
                                "title": "Introduction",
                                "duration_minutes": 25,
                                "activities": [
                                    {
                                        "type": "explanation",
                                        "content": "Explain like terms.",
                                    }
                                ],
                            }
                        ],
                    },
                    {"homework": ["Simplify 3x + 2x"]},
                ]
            ),
        ) as mock_llm,
    ):
        raw_result = await create_lesson_plan(
            class_id=2,
            subject="Mathematics",
            topic="Algebra",
            lesson_title="Introduction to Algebra",
        )

    payload = json.loads(raw_result)
    assert "error" not in payload
    assert payload["topic"] == "Algebra"
    assert payload["learning_objectives"] == ["Simplify algebraic expressions"]
    assert mock_llm.await_count == 3
    assert (
        mock_search.await_args.kwargs["n_results"]
        == tool_settings.search_knowledge_n_results
    )


def test_active_system_prompt_requires_coverage_verification_before_offering() -> None:
    prompt_text = prompt_manager.get_active_prompt(Prompt.TWIGA_AGENT_SYSTEM.value)
    assert "WITHOUT suggesting specific lesson titles" in prompt_text
    assert "verify substantive coverage" in prompt_text
    assert "verified textbook sections/passages" in prompt_text
