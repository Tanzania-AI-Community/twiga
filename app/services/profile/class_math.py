"""Pure rules for a teacher's set of classes: limits and the class_info shape."""

from collections.abc import Mapping

from app.database.enums import GradeLevel, SubjectName
from app.services.profile.errors import ProfileErrorCode, ProfileUpdateError

MAX_SUBJECTS = 3
MAX_CLASSES = 10

ClassKey = tuple[SubjectName, GradeLevel]


def check_limits(target: frozenset[int], class_keys: Mapping[int, ClassKey]) -> None:
    """Raise when the resulting classes are over the limits."""
    subjects = {class_keys[class_id][0] for class_id in target}
    if len(subjects) > MAX_SUBJECTS or len(target) > MAX_CLASSES:
        raise ProfileUpdateError(
            ProfileErrorCode.limit_exceeded,
            f"You can have up to {MAX_SUBJECTS} subjects and {MAX_CLASSES} "
            "classes in total. Tell me which ones to keep.",
        )


def build_class_info(
    target: frozenset[int], class_keys: Mapping[int, ClassKey]
) -> dict[str, list[str]]:
    """Project class IDs into the `users.class_info` JSON shape."""
    grade_order = list(GradeLevel)
    grades_by_subject: dict[SubjectName, set[GradeLevel]] = {}
    for class_id in target:
        subject, grade = class_keys[class_id]
        grades_by_subject.setdefault(subject, set()).add(grade)

    return {
        subject.value: [grade.value for grade in sorted(grades, key=grade_order.index)]
        for subject, grades in sorted(
            grades_by_subject.items(), key=lambda item: item[0].value
        )
    }
