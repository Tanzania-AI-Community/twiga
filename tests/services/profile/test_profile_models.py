from collections.abc import Callable

from app.database.models import User
from app.services.profile.models import (
    ProfileErrorCode,
    ProfileSnapshot,
    ProfileUpdateError,
    is_complete,
    missing_fields,
)

UserFactory = Callable[..., User]


def test_missing_fields(make_user: UserFactory) -> None:
    assert missing_fields(make_user(name=None)) == ("name", "classes")
    assert missing_fields(make_user(class_ids=[101], name=None)) == ("name",)
    assert missing_fields(make_user()) == ("classes",)
    assert is_complete(make_user(class_ids=[101]))


def test_completion_reads_taught_classes_not_the_class_info_cache(
    make_user: UserFactory,
) -> None:
    """A teacher with no class IDs would break every curriculum tool."""
    user = make_user()
    user.class_info = {"geography": ["os1"]}  # cache says yes, the source says no

    assert not is_complete(user)


def test_snapshot_tool_payload(make_user: UserFactory) -> None:
    snapshot = ProfileSnapshot.from_user(
        make_user(class_ids=[101, 102]), rejected=("French",)
    )

    assert snapshot.to_tool_payload() == {
        "ok": True,
        "profile": {"name": "Ali", "classes": "Geography 🌎 (Form 1, Form 2)"},
        "missing": [],
        "rejected": ["French"],
    }


def test_snapshot_without_classes_reads_naturally(make_user: UserFactory) -> None:
    snapshot = ProfileSnapshot.from_user(make_user())

    assert snapshot.classes == "No classes assigned"
    assert snapshot.missing == ("classes",)


def test_error_tool_payload() -> None:
    error = ProfileUpdateError(ProfileErrorCode.invalid_name, "Letters only.")

    assert error.to_tool_payload() == {
        "ok": False,
        "error": "invalid_name",
        "detail": "Letters only.",
    }
