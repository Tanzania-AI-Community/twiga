from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from app.database import db


class _SessionContext:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _patched_session(session: MagicMock):
    return patch(
        "app.database.db.get_session", MagicMock(return_value=_SessionContext(session))
    )


async def test_hides_every_message_of_only_that_user() -> None:
    session = MagicMock()
    session.execute = AsyncMock()

    with _patched_session(session):
        await db.hide_conversation_history(7)

    statement = session.execute.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(statement).split())
    assert sql == (
        "UPDATE messages SET is_present_in_conversation=false "
        "WHERE messages.user_id = 7"
    )


async def test_wraps_failures() -> None:
    session = MagicMock()
    session.execute = AsyncMock(side_effect=RuntimeError("boom"))

    with (
        _patched_session(session),
        pytest.raises(Exception, match="Failed to hide conversation history"),
    ):
        await db.hide_conversation_history(7)
