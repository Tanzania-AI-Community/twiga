"""Teacher profile (name, subjects and forms): validation and the only writer."""

from app.services.profile.catalog import Catalog, available_catalog
from app.services.profile.models import (
    ProfileErrorCode,
    ProfileSnapshot,
    ProfileUpdateError,
    is_complete,
)
from app.services.profile.service import set_classes, set_name

__all__ = [
    "Catalog",
    "ProfileErrorCode",
    "ProfileSnapshot",
    "ProfileUpdateError",
    "available_catalog",
    "is_complete",
    "set_classes",
    "set_name",
]
