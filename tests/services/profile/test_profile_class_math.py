import pytest

from app.database.enums import GradeLevel, SubjectName
from app.services.profile.class_math import MAX_CLASSES, build_class_info, check_limits
from app.services.profile.errors import ProfileErrorCode, ProfileUpdateError


def _keys(*subjects: SubjectName, per_subject: int = 1) -> dict:
    grades = list(GradeLevel)
    return {
        index * 100 + offset: (subject, grades[offset])
        for index, subject in enumerate(subjects, start=1)
        for offset in range(per_subject)
    }


def test_check_limits_accepts_three_subjects() -> None:
    keys = _keys(SubjectName.geography, SubjectName.english, SubjectName.history)

    check_limits(frozenset(keys), keys)


def test_check_limits_rejects_a_fourth_subject() -> None:
    keys = _keys(
        SubjectName.geography,
        SubjectName.english,
        SubjectName.history,
        SubjectName.physics,
    )

    with pytest.raises(ProfileUpdateError) as error:
        check_limits(frozenset(keys), keys)

    assert error.value.code is ProfileErrorCode.limit_exceeded


def test_check_limits_rejects_too_many_classes() -> None:
    keys = _keys(SubjectName.geography, SubjectName.english, per_subject=6)
    assert len(keys) > MAX_CLASSES

    with pytest.raises(ProfileUpdateError) as error:
        check_limits(frozenset(keys), keys)

    assert error.value.code is ProfileErrorCode.limit_exceeded


def test_build_class_info_groups_and_orders_grades() -> None:
    keys = {
        1: (SubjectName.geography, GradeLevel.as1),
        2: (SubjectName.geography, GradeLevel.os2),
        3: (SubjectName.english, GradeLevel.os1),
    }

    assert build_class_info(frozenset(keys), keys) == {
        "english": ["os1"],
        "geography": ["os2", "as1"],
    }
