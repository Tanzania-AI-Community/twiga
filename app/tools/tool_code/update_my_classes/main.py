import json
from typing import Any

from app.database.models import User
from app.services.profile import ProfileUpdateError, profile_service
from app.services.profile.parsing import parse_class_requests


async def update_my_classes(classes: list[dict[str, Any]], user: User) -> str:
    """Replace the subjects and forms the teacher teaches with `classes`.

    `user` is injected server-side (see `app/tools/internal_args.py`) and is
    never part of the tool schema, so the model can only change this teacher.
    """
    parsed = parse_class_requests(classes)
    try:
        snapshot = await profile_service.update_classes(
            user, parsed.requested, unrecognized=parsed.unrecognized
        )
    except ProfileUpdateError as error:
        return json.dumps(error.to_tool_payload())
    return json.dumps(snapshot.to_tool_payload())
