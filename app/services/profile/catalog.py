"""The subjects and forms a teacher can choose, and the labels the model uses.

The catalog is the profile tools' only vocabulary: the labels it puts in the
tool schema are exactly the labels it accepts back, so the two cannot drift.
Subjects are named by their enum value ("geography"), forms by their display
name ("Form 2").
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Any

import app.database.db as db
from app.database.enums import GradeLevel, SubjectClassStatus, SubjectName
from app.database.models import Subject
from app.services.profile.class_math import ClassKey
from app.services.profile.models import SubjectForms

CATALOG_TTL_SECONDS = 300.0
_MAX_LABEL_LENGTH = 40


def _key(label: Any) -> str:
    """Labels match exactly, ignoring case and extra whitespace."""
    return " ".join(str(label).split()).casefold()


def _echo(label: Any) -> str:
    """A label the model sent, bounded before it is reported back."""
    return " ".join(str(label).split())[:_MAX_LABEL_LENGTH]


_SUBJECTS_BY_LABEL = {_key(subject.value): subject for subject in SubjectName}
_GRADES_BY_LABEL = {_key(grade.display_format): grade for grade in GradeLevel}


@dataclass(frozen=True)
class Catalog:
    classes: Mapping[SubjectName, Mapping[GradeLevel, int]]

    def class_id(self, subject: SubjectName, grade: GradeLevel) -> int | None:
        return self.classes.get(subject, {}).get(grade)

    def offers(self, subject: SubjectName) -> bool:
        return bool(self.classes.get(subject))

    def class_keys(self) -> dict[int, ClassKey]:
        return {
            class_id: (subject, grade)
            for subject, grades in self.classes.items()
            for grade, class_id in grades.items()
        }

    def subject_labels(self) -> list[str]:
        """Subject labels for the tool schema, alphabetical."""
        return sorted(subject.value for subject in self.classes)

    def form_labels(self) -> list[str]:
        """Labels of the forms any subject offers, in curriculum order."""
        offered = {grade for grades in self.classes.values() for grade in grades}
        return [grade.display_format for grade in GradeLevel if grade in offered]


def parse_classes(
    classes: Iterable[Mapping[str, Any]] | None,
) -> tuple[list[SubjectForms], list[str]]:
    """Map the model's `[{"subject": ..., "forms": [...]}]` by exact label.

    Returns the parsed subjects and the labels that matched nothing. A subject
    whose forms all failed to match is only reported, never saved without forms.
    """
    requested: list[SubjectForms] = []
    rejected: list[str] = []
    for item in classes or []:
        raw_subject = item.get("subject", "")
        subject = _SUBJECTS_BY_LABEL.get(_key(raw_subject))
        if subject is None:
            rejected.append(_echo(raw_subject))
            continue

        raw_forms = item.get("forms") or []
        grades: set[GradeLevel] = set()
        for form in raw_forms:
            grade = _GRADES_BY_LABEL.get(_key(form))
            if grade is None:
                rejected.append(_echo(f"{raw_subject} {form}"))
            else:
                grades.add(grade)
        if grades or not raw_forms:
            requested.append(SubjectForms(subject=subject, grades=frozenset(grades)))
    return requested, rejected


def build_catalog(subjects: Iterable[Subject]) -> Catalog:
    classes: dict[SubjectName, dict[GradeLevel, int]] = {}
    for subject in subjects:
        for class_ in subject.subject_classes or []:
            if class_.id is None or class_.status != SubjectClassStatus.active:
                continue
            classes.setdefault(subject.name, {})[class_.grade_level] = class_.id
    return Catalog(classes=classes)


_cached: tuple[float, Catalog] | None = None


async def available_catalog() -> Catalog:
    """The active classes, reloaded at most every `CATALOG_TTL_SECONDS`.

    The catalog only changes when content is ingested. Callers that arrive
    together after it expires may each load it; they get the same data.
    """
    global _cached
    now = monotonic()
    if _cached is None or now - _cached[0] >= CATALOG_TTL_SECONDS:
        _cached = (now, build_catalog(await db.read_subjects() or []))
    return _cached[1]
