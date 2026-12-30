import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.clients.agent_client import AgentClient
from app.clients.client_base import BUFFERED_RESPONSE, GeneratedResponse
from app.services.conversation_summary_service import SummaryRequestContext
from app.database.enums import MessageRole
from app.database.models import Message, User


def _make_user() -> User:
    return User(id=7, name="Integration User", wa_id="255700000007")


def _make_user_message(content: str) -> Message:
    return Message(user_id=7, role=MessageRole.user, content=content)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_generate_response_buffers_without_overlapping_llm_calls() -> (
    None
):
    client = AgentClient()
    user = _make_user()
    llm_call_count = 0

    async def slow_llm_request(*_args, **_kwargs) -> AIMessage:
        nonlocal llm_call_count
        llm_call_count += 1
        if llm_call_count == 1:
            await asyncio.sleep(0.05)
        return AIMessage(content=f"answer-{llm_call_count}")

    async def build_api_messages(user, messages_to_process, prompt=None):
        api_messages = [SystemMessage(content="system")]
        for message in messages_to_process:
            api_messages.append(HumanMessage(content=message.content or ""))
        message_ids = tuple(
            message.id if message.id is not None else index
            for index, message in enumerate(messages_to_process, start=1)
        )
        return api_messages, SummaryRequestContext(user.id, message_ids, message_ids)

    with (
        patch.object(client, "_build_api_messages", build_api_messages),
        patch(
            "app.clients.agent_client.async_llm_request",
            AsyncMock(side_effect=slow_llm_request),
        ),
    ):
        first_task = asyncio.create_task(
            client.generate_response(user, _make_user_message("first message"))
        )
        await asyncio.sleep(0.01)
        buffered = await client.generate_response(
            user, _make_user_message("second message while busy")
        )
        first_result = await first_task

    assert buffered is BUFFERED_RESPONSE
    assert isinstance(first_result, GeneratedResponse)
    assert llm_call_count >= 1
    assert all(
        message.role == MessageRole.assistant for message in first_result.messages
    )
