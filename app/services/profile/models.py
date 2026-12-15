"""Types of the teacher profile: requests, results and refusals."""

from dataclasses import dataclass
from enum import Enum
from typing import Literal

from app.database.enums import GradeLevel, SubjectName
from app.database.models import User

MissingField = Literal["name", "classes"]


class ProfileErrorCode(str, Enum):
    """Why a profile update was refused. Values are part of the tool contract
    and the `result` label of `twiga_profile_updates_total`."""

    invalid_name = "invalid_name"
    unavailable = "unavailable"
    limit_exceeded = "limit_exceeded"
    missing_forms = "missing_forms"


class ProfileUpdateError(Exception):
    """A refused profile update; `detail` tells the model what to ask for."""

    def __init__(self, code: ProfileErrorCode, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def to_tool_payload(self) -> dict:
        return {"ok": False, "error": self.code.value, "detail": self.detail}


@dataclass(frozen=True)
class SubjectForms:
    """One subject and the forms it is taught in."""

    subject: SubjectName
    grades: frozenset[GradeLevel] = frozenset()


def missing_fields(user: User) -> tuple[MissingField, ...]:
    """What the profile still lacks.

    Classes are read from `taught_classes`, the source of truth the curriculum
    tools use, never from the `class_info` cache.
    """
    missing: list[MissingField] = []
    if not user.name:
        missing.append("name")
    if not user.taught_classes:
        missing.append("classes")
    return tuple(missing)


def is_complete(user: User) -> bool:
    return not missing_fields(user)


@dataclass(frozen=True)
class ProfileSnapshot:
    """The saved profile, as a profile tool reports it to the model."""

    name: str | None
    classes: str  # readable text from the `class_info` cache, like the prompts
    missing: tuple[MissingField, ...] = ()
    # Requested items that could not be saved, for the reply
    rejected: tuple[str, ...] = ()

    @classmethod
    def from_user(cls, user: User, rejected: tuple[str, ...] = ()) -> "ProfileSnapshot":
        return cls(
            name=user.name,
            classes=user.formatted_class_info,
            missing=missing_fields(user),
            rejected=rejected,
        )

    def to_tool_payload(self) -> dict:
        return {
            "ok": True,
            "profile": {"name": self.name, "classes": self.classes},
            "missing": list(self.missing),
            "rejected": list(self.rejected),
        }
