"""The only writer of a teacher's name and classes.

Every update is validated here, whatever the model sent, and every outcome is
counted in `twiga_profile_updates_total`. Values such as the name are never
logged.
"""

import logging
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal

import app.database.db as db
from app.database.enums import GradeLevel, SubjectName
from app.database.models import User
from app.monitoring.metrics import record_profile_update
from app.services.profile.catalog import Catalog, available_catalog, parse_classes
from app.services.profile.models import (
    ProfileErrorCode,
    ProfileSnapshot,
    ProfileUpdateError,
    SubjectForms,
)

logger = logging.getLogger(__name__)

ProfileField = Literal["name", "classes"]

MAX_NAME_LENGTH = 50  # users.name is VARCHAR(50)
MAX_NAME_WORDS = 5
MAX_SUBJECTS = 3
MAX_CLASSES = 10
# Letters in any script plus these; phone keyboards type ’ for an apostrophe
_NAME_PUNCTUATION = frozenset(" '’-.")
_RESERVED_NAME = "twiga"
_GRADE_ORDER = list(GradeLevel)


async def set_name(user: User, raw_name: str) -> ProfileSnapshot:
    with _recorded(user, "name"):
        user.name = _validate_name(raw_name)
        await db.update_user(user)
    return ProfileSnapshot.from_user(await _reload(user))


async def set_classes(
    user: User, classes: Iterable[Mapping[str, Any]] | None
) -> ProfileSnapshot:
    """Replace the teacher's classes with `classes`; return the new profile.

    `classes` is the model's `[{"subject": ..., "forms": [...]}]`. Replacing is
    idempotent, so a re-run turn cannot change the result.
    """
    with _recorded(user, "classes"):
        catalog = await available_catalog()
        requested, rejected = parse_classes(classes)
        class_ids, grades_by_subject = _resolve(catalog, requested, rejected)
        if not class_ids:
            raise _nothing_to_save(catalog, rejected)
        _check_limits(class_ids, grades_by_subject)

        fresh_user = await _reload(user)
        current = {taught.class_id for taught in fresh_user.taught_classes or []}
        if class_ids != current:
            assert fresh_user.id is not None
            await db.set_teacher_classes(
                fresh_user.id, sorted(class_ids), _class_info(grades_by_subject)
            )
    return ProfileSnapshot.from_user(await _reload(user), rejected=tuple(rejected))


def _validate_name(raw: str) -> str:
    """Return the normalised name, or refuse it.

    The name is rendered into the system prompt on every turn (as data, inside
    <teacher_name>), so only short, plain names are accepted.
    """
    name = " ".join(unicodedata.normalize("NFC", raw).split())
    is_valid = (
        0 < len(name) <= MAX_NAME_LENGTH
        and len(name.split()) <= MAX_NAME_WORDS
        and any(unicodedata.category(c).startswith("L") for c in name)
        and all(
            unicodedata.category(c)[0] in "LM" or c in _NAME_PUNCTUATION for c in name
        )
        and name.casefold() != _RESERVED_NAME
    )
    if not is_valid:
        raise ProfileUpdateError(
            ProfileErrorCode.invalid_name,
            "Please send just the name you want to be called, using letters only "
            f"and up to {MAX_NAME_LENGTH} characters.",
        )
    return name


def _resolve(
    catalog: Catalog, requested: list[SubjectForms], rejected: list[str]
) -> tuple[set[int], dict[SubjectName, set[GradeLevel]]]:
    """Map requested subjects and forms to offered class IDs.

    Anything the catalog does not offer is appended to `rejected`.
    """
    class_ids: set[int] = set()
    grades_by_subject: dict[SubjectName, set[GradeLevel]] = {}
    for item in requested:
        if not catalog.offers(item.subject):
            rejected.append(item.subject.value)
            continue
        if not item.grades:
            raise ProfileUpdateError(
                ProfileErrorCode.missing_forms,
                f"Which forms do you teach {item.subject.value} in?",
            )
        for grade in sorted(item.grades, key=_GRADE_ORDER.index):
            class_id = catalog.class_id(item.subject, grade)
            if class_id is None:
                rejected.append(f"{item.subject.value} {grade.display_format}")
            else:
                class_ids.add(class_id)
                grades_by_subject.setdefault(item.subject, set()).add(grade)
    return class_ids, grades_by_subject


def _nothing_to_save(catalog: Catalog, rejected: list[str]) -> ProfileUpdateError:
    if rejected:
        return ProfileUpdateError(
            ProfileErrorCode.unavailable,
            f"Not available yet: {', '.join(rejected)}. "
            f"Available subjects: {', '.join(catalog.subject_labels())}.",
        )
    return ProfileUpdateError(
        ProfileErrorCode.missing_forms,
        "Tell me which subjects you teach and in which forms.",
    )


def _check_limits(
    class_ids: set[int], grades_by_subject: Mapping[SubjectName, set[GradeLevel]]
) -> None:
    if len(grades_by_subject) > MAX_SUBJECTS or len(class_ids) > MAX_CLASSES:
        raise ProfileUpdateError(
            ProfileErrorCode.limit_exceeded,
            f"You can have up to {MAX_SUBJECTS} subjects and {MAX_CLASSES} "
            "classes in total. Tell me which ones to keep.",
        )


def _class_info(
    grades_by_subject: Mapping[SubjectName, set[GradeLevel]],
) -> dict[str, list[str]]:
    """The `users.class_info` JSON: subjects and grades in a stable order."""
    return {
        subject.value: [grade.value for grade in sorted(grades, key=_GRADE_ORDER.index)]
        for subject, grades in sorted(
            grades_by_subject.items(), key=lambda item: item[0].value
        )
    }


async def _reload(user: User) -> User:
    """Fetch the user with `taught_classes -> class_ -> subject_` loaded."""
    fresh_user = await db.get_user_by_waid(user.wa_id)
    if fresh_user is None:
        raise ValueError("User not found while updating the profile.")
    return fresh_user


@contextmanager
def _recorded(user: User, field: ProfileField) -> Iterator[None]:
    """Count and log a refusal or a success; unexpected errors are not counted."""
    try:
        yield
    except ProfileUpdateError as error:
        _record(user, field, error.code.value)
        raise
    _record(user, field, "ok")


def _record(user: User, field: ProfileField, result: str) -> None:
    record_profile_update(field, result)
    logger.info("profile.update user_id=%s field=%s result=%s", user.id, field, result)
