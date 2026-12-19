"""Regression tests for per-user turn serialization and race prevention (Issue #369)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.exceptions import LockNotOwnedError, RedisError

import app.database.enums as enums
from app.clients.agent_client import AgentClient
from app.database.models import Message, User
from app.redis.redis_keys import RedisKeys
from app.services.messaging_service import MessagingService
from app.services.user_turn_coordinator import UserTurnCoordinator


@pytest.fixture(autouse=True)
def _no_pending_profile_name():
    with patch(
        "app.services.messaging_service.db.get_latest_user_message_by_role",
        AsyncMock(return_value=None),
    ):
        yield


@pytest.mark.asyncio
async def test_second_message_cannot_overtake_first_reply_during_save_and_send() -> (
    None
):
    """A follow-up must wait until the first reply finishes saving and sending."""
    coordinator = UserTurnCoordinator()
    service = MessagingService()
    user = User(id=101, wa_id="255700001001", name="Teacher")
    first_msg = Message(
        id=1, user_id=101, role=enums.MessageRole.user, content="Help me plan a lesson"
    )
    second_msg = Message(
        id=2, user_id=101, role=enums.MessageRole.user, content="Make it 30 minutes"
    )

    events: list[str] = []
    first_entered_send = asyncio.Event()
    release_first_send = asyncio.Event()

    async def fake_generate(*, user, message):
        events.append(f"generate:{message.id}")
        return [
            Message(
                user_id=user.id,
                role=enums.MessageRole.assistant,
                content=f"reply:{message.id}",
            )
        ]

    async def fake_persist(*, user, content, source_chunk_ids=None):
        events.append(f"save:{content}")
        return Message(
            id=10, user_id=user.id, role=enums.MessageRole.assistant, content=content
        )

    async def fake_send(wa_id, text):
        events.append(f"send_start:{text}")
        if text == "reply:1":
            first_entered_send.set()
            await release_first_send.wait()
        events.append(f"send_done:{text}")
        return True

    with (
        patch(
            "app.services.messaging_service.user_turn_coordinator",
            coordinator,
        ),
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(side_effect=fake_generate),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(side_effect=fake_persist),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(side_effect=fake_send),
        ),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        task1 = asyncio.create_task(service.handle_chat_message(user, first_msg))
        await first_entered_send.wait()

        # Second message arrives while the first reply is mid-send
        task2 = asyncio.create_task(service.handle_chat_message(user, second_msg))
        await asyncio.sleep(0.02)
        assert "generate:2" not in events

        release_first_send.set()
        res1, res2 = await asyncio.gather(task1, task2)

    assert res1.status_code == 200
    assert res2.status_code == 200
    assert events == [
        "generate:1",
        "save:reply:1",
        "send_start:reply:1",
        "send_done:reply:1",
        "generate:2",
        "save:reply:2",
        "send_start:reply:2",
        "send_done:reply:2",
    ]
    assert coordinator.active_lock_count == 0


@pytest.mark.asyncio
async def test_other_users_are_not_blocked_by_another_users_turn() -> None:
    """User B completes immediately while User A is blocked in delivery."""
    coordinator = UserTurnCoordinator()
    user_a_entered = asyncio.Event()
    release_user_a = asyncio.Event()
    order: list[str] = []

    async def run_a() -> None:
        async with coordinator.user_turn(1):
            order.append("a_start")
            user_a_entered.set()
            await release_user_a.wait()
            order.append("a_end")

    async def run_b() -> None:
        async with coordinator.user_turn(2):
            order.append("b_done")

    task_a = asyncio.create_task(run_a())
    await user_a_entered.wait()
    await run_b()
    release_user_a.set()
    await task_a

    assert order == ["a_start", "b_done", "a_end"]
    assert coordinator.active_lock_count == 0


@pytest.mark.asyncio
async def test_waiting_message_still_runs_when_previous_turn_fails() -> None:
    """A failure in turn 1 releases the lock so turn 2 is not dropped or stuck."""
    coordinator = UserTurnCoordinator()
    service = MessagingService()
    user = User(id=202, wa_id="255700002002", name="Teacher")
    first_msg = Message(
        id=1, user_id=202, role=enums.MessageRole.user, content="First message"
    )
    second_msg = Message(
        id=2, user_id=202, role=enums.MessageRole.user, content="Second message"
    )

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    sent: list[str] = []

    async def fake_generate(*, user, message):
        if message.id == 1:
            first_started.set()
            await release_first.wait()
            raise RuntimeError("transient LLM failure")
        return [
            Message(
                user_id=user.id,
                role=enums.MessageRole.assistant,
                content="Second reply",
            )
        ]

    async def fake_send(wa_id, text):
        sent.append(text)
        return True

    with (
        patch("app.services.messaging_service.user_turn_coordinator", coordinator),
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(side_effect=fake_generate),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch.object(service, "_persist_visible_assistant_message", AsyncMock()),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(side_effect=fake_send),
        ),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        task1 = asyncio.create_task(service.handle_chat_message(user, first_msg))
        await first_started.wait()
        task2 = asyncio.create_task(service.handle_chat_message(user, second_msg))
        await asyncio.sleep(0.02)
        release_first.set()

        with pytest.raises(RuntimeError, match="transient LLM failure"):
            await task1
        res2 = await task2

    assert res2.status_code == 200
    assert sent == ["Second reply"]
    assert coordinator.active_lock_count == 0


@pytest.mark.asyncio
async def test_redis_distributed_lock_is_acquired_and_released() -> None:
    """When Redis is available, turns acquire and release the per-user Redis lock."""
    coordinator = UserTurnCoordinator(
        redis_lock_timeout_seconds=60.0,
        redis_blocking_timeout_seconds=30.0,
    )
    fake_lock = MagicMock()
    fake_lock.acquire = AsyncMock(return_value=True)
    fake_lock.release = AsyncMock()
    fake_redis = MagicMock()
    fake_redis.lock.return_value = fake_lock

    with patch(
        "app.services.user_turn_coordinator.get_redis_client",
        return_value=fake_redis,
    ):
        async with coordinator.user_turn(42):
            fake_redis.lock.assert_called_once_with(
                RedisKeys.USER_TURN_LOCK(42),
                timeout=60.0,
                blocking_timeout=30.0,
            )
            fake_lock.acquire.assert_awaited_once_with(blocking=True)
            fake_lock.release.assert_not_awaited()

    fake_lock.release.assert_awaited_once()
    assert coordinator.active_lock_count == 0


@pytest.mark.asyncio
async def test_redis_errors_degrade_gracefully_to_local_lock() -> None:
    """Redis acquire/release errors never break turn execution."""
    coordinator = UserTurnCoordinator()

    # Case 1: acquire fails with RedisError
    failing_acquire_lock = MagicMock()
    failing_acquire_lock.acquire = AsyncMock(side_effect=RedisError("connection lost"))
    failing_acquire_lock.release = AsyncMock()
    fake_redis = MagicMock()
    fake_redis.lock.return_value = failing_acquire_lock

    ran = False
    with patch(
        "app.services.user_turn_coordinator.get_redis_client",
        return_value=fake_redis,
    ):
        async with coordinator.user_turn(7):
            ran = True
    assert ran
    failing_acquire_lock.release.assert_not_awaited()

    # Case 2: release fails with LockNotOwnedError (e.g., lock TTL expired)
    expired_lock = MagicMock()
    expired_lock.acquire = AsyncMock(return_value=True)
    expired_lock.release = AsyncMock(side_effect=LockNotOwnedError("expired"))
    fake_redis.lock.return_value = expired_lock

    with patch(
        "app.services.user_turn_coordinator.get_redis_client",
        return_value=fake_redis,
    ):
        async with coordinator.user_turn(7):
            pass
    expired_lock.release.assert_awaited_once()
    assert coordinator.active_lock_count == 0


@pytest.mark.asyncio
async def test_agent_client_failure_does_not_drop_late_buffered_messages() -> None:
    """If a turn fails, messages buffered after capture stay in the processor."""
    client = AgentClient()
    user = User(id=303, wa_id="255700003003", name="Teacher")
    first = Message(id=1, user_id=303, role=enums.MessageRole.user, content="First")
    late = Message(id=2, user_id=303, role=enums.MessageRole.user, content="Late")

    async def failing_preprocess(*, user, prompt, messages_to_process):
        # Simulate a late message arriving in the processor right before a crash
        client._get_processor(user.id).add_message(late)
        raise RuntimeError("boom")

    with patch.object(
        client, "_preprocess_messages", AsyncMock(side_effect=failing_preprocess)
    ):
        result = await client.generate_response(user, first)

    assert result is None
    processor = client._get_processor(user.id)
    assert processor.get_pending_messages() == [late]
