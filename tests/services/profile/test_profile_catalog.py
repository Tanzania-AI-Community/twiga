from unittest.mock import AsyncMock

import pytest

import app.services.profile.catalog as catalog_module
from app.database.enums import GradeLevel, SubjectName
from app.database.models import Subject
from app.services.profile.catalog import Catalog, available_catalog, parse_classes
from app.services.profile.models import SubjectForms


def forms(subject: SubjectName, *grades: GradeLevel) -> SubjectForms:
    return SubjectForms(subject=subject, grades=frozenset(grades))


# --- catalog ----------------------------------------------------------------


def test_build_catalog_keeps_only_active_classes(catalog: Catalog) -> None:
    assert catalog.class_id(SubjectName.geography, GradeLevel.os2) == 102
    assert catalog.class_id(SubjectName.geography, GradeLevel.as1) is None
    assert not catalog.offers(SubjectName.commerce)


def test_labels_for_the_tool_schema(catalog: Catalog) -> None:
    assert catalog.subject_labels() == [
        "chemistry",
        "english",
        "geography",
        "history",
        "physics",
    ]
    assert catalog.form_labels() == ["Form 1", "Form 2", "Form 3", "Form 4"]


def test_class_keys_reverse_lookup(catalog: Catalog) -> None:
    assert catalog.class_keys()[201] == (SubjectName.english, GradeLevel.os1)


def test_every_schema_label_parses_back(catalog: Catalog) -> None:
    """The labels offered to the model are exactly the labels accepted."""
    for subject in catalog.subject_labels():
        requested, rejected = parse_classes(
            [{"subject": subject, "forms": catalog.form_labels()}]
        )
        assert rejected == []
        assert requested[0].subject.value == subject
        assert len(requested[0].grades) == len(catalog.form_labels())


# --- parse_classes ----------------------------------------------------------


def test_parses_labels_ignoring_case_and_spacing() -> None:
    requested, rejected = parse_classes(
        [{"subject": " Geography ", "forms": ["form 1", "FORM  2"]}]
    )

    assert requested == [forms(SubjectName.geography, GradeLevel.os1, GradeLevel.os2)]
    assert rejected == []


@pytest.mark.parametrize("subject", ["maths", "jiografia", "Geography 🌎", "French"])
def test_synonyms_and_unknown_subjects_are_rejected(subject: str) -> None:
    requested, rejected = parse_classes([{"subject": subject, "forms": ["Form 1"]}])

    assert requested == []
    assert rejected == [subject]


def test_unknown_forms_are_reported_and_known_ones_kept() -> None:
    requested, rejected = parse_classes(
        [{"subject": "history", "forms": ["Form 3", "kidato cha pili"]}]
    )

    assert requested == [forms(SubjectName.history, GradeLevel.os3)]
    assert rejected == ["history kidato cha pili"]


def test_subject_whose_forms_all_fail_is_not_saved_without_forms() -> None:
    requested, rejected = parse_classes([{"subject": "history", "forms": ["F9"]}])

    assert requested == []
    assert rejected == ["history F9"]


def test_subject_without_forms_is_kept_so_the_service_can_ask() -> None:
    requested, rejected = parse_classes([{"subject": "history", "forms": []}])

    assert requested == [forms(SubjectName.history)]
    assert rejected == []


def test_missing_input_and_long_labels() -> None:
    assert parse_classes(None) == ([], [])

    _, rejected = parse_classes([{"subject": "x" * 200, "forms": ["Form 1"]}])
    assert rejected == ["x" * 40]


# --- available_catalog ------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setattr(catalog_module, "monotonic", lambda: now[0])
    monkeypatch.setattr(catalog_module, "_cached", None)
    return now


async def test_available_catalog_is_reused_until_the_ttl_expires(
    monkeypatch: pytest.MonkeyPatch,
    clock: list[float],
    catalog_subjects: list[Subject],
) -> None:
    read_subjects = AsyncMock(return_value=catalog_subjects)
    monkeypatch.setattr(catalog_module.db, "read_subjects", read_subjects)

    catalog = await available_catalog()
    clock[0] = catalog_module.CATALOG_TTL_SECONDS - 1
    await available_catalog()
    assert read_subjects.await_count == 1
    assert catalog.offers(SubjectName.history)

    clock[0] = catalog_module.CATALOG_TTL_SECONDS
    await available_catalog()
    assert read_subjects.await_count == 2
