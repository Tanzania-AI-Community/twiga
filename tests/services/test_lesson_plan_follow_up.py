import copy

import pytest

from app.services.lesson_plan_follow_up import (
    extract_teacher_follow_up_from_reply,
    is_teacher_follow_up,
    separate_teacher_follow_ups,
    split_trailing_follow_up,
)
from app.services.lesson_plan_pdf_generation_service import (
    build_lesson_plan_latex_body,
)
from app.tools.tool_code.create_lesson_plan.main import format_lesson_plan_as_text

SAMPLE_LESSON_PLAN = {
    "lesson_title": "Introduction to Algebra",
    "subject": "Mathematics",
    "topic": "Equations",
    "duration_minutes": 45,
    "learning_objectives": ["Solve linear equations"],
    "key_concepts": ["Balance method"],
    "materials_preparation": {
        "materials_needed": ["Whiteboard"],
        "teacher_preparation": ["Prepare examples"],
    },
    "lesson_flow": [
        {
            "title": "Introduction",
            "duration_minutes": 25,
            "activities": [{"type": "explanation", "content": "Explain balance"}],
        },
        {
            "title": "Closure",
            "duration_minutes": 5,
            "activities": [
                {"type": "closure", "content": "Summarise the lesson with the class."}
            ],
        },
    ],
    "homework": ["Complete exercise 1"],
}


@pytest.mark.parametrize(
    "text",
    [
        "Would you like for this to be simpler?",
        "Would you like me to make this lesson plan shorter?",
        "Should I prepare a simpler version?",
        "Let me know if you want any changes.",
        "*Would you like me to translate this into Swahili?*",
        "Je, ungependa nirahisishe somo hili?",
    ],
)
def test_teacher_follow_ups_are_detected(text: str) -> None:
    assert is_teacher_follow_up(text)


@pytest.mark.parametrize(
    "text",
    [
        "Would you like to try this at home?",
        "Ask students: Would you like to share your answer?",
        "Students work in pairs and explain their steps.",
        "Je, ungependa kujaribu swali hili nyumbani?",
        "Complete exercise 1.",
        "Here is your lesson plan.",
    ],
)
def test_student_facing_and_neutral_text_is_not_a_follow_up(text: str) -> None:
    assert not is_teacher_follow_up(text)


def test_split_trailing_follow_up_keeps_lesson_text() -> None:
    assert split_trailing_follow_up(
        "Summarise the lesson.\n\nWould you like for this to be simpler?"
    ) == ("Summarise the lesson.", "Would you like for this to be simpler?")
    assert split_trailing_follow_up(
        "Summarise the lesson. Would you like for this to be simpler?"
    ) == ("Summarise the lesson.", "Would you like for this to be simpler?")
    assert split_trailing_follow_up("Summarise the lesson.") == (
        "Summarise the lesson.",
        None,
    )


def test_follow_up_in_last_homework_item_is_removed_from_plan() -> None:
    plan = copy.deepcopy(SAMPLE_LESSON_PLAN)
    plan["homework"].append("Would you like for this to be simpler?")

    cleaned, follow_ups = separate_teacher_follow_ups(plan)

    assert follow_ups == ["Would you like for this to be simpler?"]
    assert cleaned["homework"] == ["Complete exercise 1"]
    assert "Would you like" not in build_lesson_plan_latex_body(cleaned)
    assert "Would you like" not in format_lesson_plan_as_text(cleaned)
    # The input is not mutated.
    assert len(plan["homework"]) == 2


def test_follow_up_appended_to_homework_text_is_split_off() -> None:
    plan = copy.deepcopy(SAMPLE_LESSON_PLAN)
    plan["homework"] = ["Complete exercise 1\n\nWould you like me to simplify this?"]

    cleaned, follow_ups = separate_teacher_follow_ups(plan)

    assert follow_ups == ["Would you like me to simplify this?"]
    assert cleaned["homework"] == ["Complete exercise 1"]


def test_follow_up_at_end_of_closure_is_removed() -> None:
    plan = copy.deepcopy(SAMPLE_LESSON_PLAN)
    plan["lesson_flow"][-1]["activities"][0][
        "content"
    ] = "Summarise the lesson with the class.\n\nWould you like for this to be simpler?"

    cleaned, follow_ups = separate_teacher_follow_ups(plan)

    assert follow_ups == ["Would you like for this to be simpler?"]
    assert (
        cleaned["lesson_flow"][-1]["activities"][0]["content"]
        == "Summarise the lesson with the class."
    )


def test_explicit_follow_up_field_is_removed_from_plan() -> None:
    plan = copy.deepcopy(SAMPLE_LESSON_PLAN)
    plan["teacher_follow_up"] = "Would you like a version in Swahili?"

    cleaned, follow_ups = separate_teacher_follow_ups(plan)

    assert follow_ups == ["Would you like a version in Swahili?"]
    assert "teacher_follow_up" not in cleaned


def test_student_questions_in_homework_stay_in_the_lesson() -> None:
    plan = copy.deepcopy(SAMPLE_LESSON_PLAN)
    plan["homework"] = ["Ask your parents: would you like to try this puzzle?"]

    cleaned, follow_ups = separate_teacher_follow_ups(plan)

    assert follow_ups == []
    assert cleaned == plan


def test_plan_without_follow_up_is_unchanged() -> None:
    cleaned, follow_ups = separate_teacher_follow_ups(SAMPLE_LESSON_PLAN)
    assert follow_ups == []
    assert cleaned == SAMPLE_LESSON_PLAN


def test_reply_follow_up_is_extracted() -> None:
    assert (
        extract_teacher_follow_up_from_reply("Would you like for this to be simpler?")
        == "Would you like for this to be simpler?"
    )


def test_generic_reply_is_not_sent_as_follow_up() -> None:
    assert extract_teacher_follow_up_from_reply("Here is your lesson plan.") is None
    assert extract_teacher_follow_up_from_reply("") is None
    assert extract_teacher_follow_up_from_reply(None) is None


def test_reply_repeating_lesson_plan_yields_only_trailing_follow_up() -> None:
    plan_text = format_lesson_plan_as_text(SAMPLE_LESSON_PLAN)
    assert extract_teacher_follow_up_from_reply(plan_text, (plan_text,)) is None
    assert (
        extract_teacher_follow_up_from_reply(
            plan_text + "\n\nWould you like for this to be simpler?",
            (plan_text,),
        )
        == "Would you like for this to be simpler?"
    )


def test_json_reply_is_ignored() -> None:
    assert extract_teacher_follow_up_from_reply('{"lesson_title": "x"}') is None
