import asyncio
import json
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.database.enums as enums
from app.clients.client_base import BUFFERED_RESPONSE
from app.database.models import Message, User
from app.services.citation_service import CitationRenderResult
from app.services.exam_delivery_service import ExamPDFDeliveryDetails
from app.services.messaging_service import MessagingService
from app.tools.tool_code.create_lesson_plan.main import format_lesson_plan_as_text
from app.utils.string_manager import StringCategory, strings

SAMPLE_LESSON_PLAN = {
    "lesson_title": "Introduction to Algebra",
    "subject": "Mathematics",
    "topic": "Equations",
    "duration_minutes": 45,
    "learning_objectives": ["Solve linear equations"],
    "key_concepts": ["Balance method"],
    "materials_preparation": {
        "materials_needed": ["Whiteboard"],
        "teacher_preparation": ["Prepare examples"],
    },
    "lesson_flow": [
        {
            "title": "Introduction",
            "duration_minutes": 10,
            "activities": [
                {"type": "instruction", "content": "Review prior knowledge"},
                {
                    "type": "exercise",
                    "prompt": "Solve $x + 2 = 5$",
                    "answer": "$x = 3$",
                },
            ],
        }
    ],
    "homework": ["Complete exercise 1"],
}


@pytest.fixture(autouse=True)
def _no_pending_profile_name():
    with patch(
        "app.services.messaging_service.db.get_latest_user_message_by_role",
        AsyncMock(return_value=None),
    ):
        yield


@pytest.mark.asyncio
async def test_command_settings_persists_visible_message() -> None:
    service = MessagingService()
    user = User(id=31, wa_id="255700000222", name="Teacher")

    with (
        patch(
            "app.services.messaging_service.strings.get_string",
            side_effect=["Settings intro", "Personal info", "Classes and subjects"],
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
    ):
        await service._command_settings(user)

    mock_send_message.assert_awaited_once_with(
        user.wa_id,
        "Settings intro",
        ["Personal info", "Classes and subjects"],
    )
    mock_persist_visible.assert_awaited_once_with(user, "Settings intro")


@pytest.mark.asyncio
async def test_profile_selection_asks_for_a_name_without_the_personal_info_flow() -> (
    None
):
    service = MessagingService()
    user = User(id=32, wa_id="255700000232", name="Teacher")
    message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="Profile",
    )

    with (
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch(
            "app.services.messaging_service.flow_client.send_user_settings_flow",
            AsyncMock(),
        ) as mock_send_settings_flow,
    ):
        response = await service.handle_settings_selection(user, message)

    assert response.status_code == 200
    mock_send_message.assert_awaited_once_with(user.wa_id, "What should I call you?")
    mock_persist_visible.assert_awaited_once_with(user, "What should I call you?")
    mock_send_settings_flow.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_info_button_asks_for_a_name() -> None:
    service = MessagingService()
    user = User(id=34, wa_id="255700000234", name="Teacher")
    message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="Personal Info",
    )
    ask_name = strings.get_string(StringCategory.SETTINGS, "ask_name")

    with (
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
    ):
        response = await service.handle_settings_selection(user, message)

    assert response.status_code == 200
    mock_send_message.assert_awaited_once_with(user.wa_id, ask_name)
    mock_persist_visible.assert_awaited_once_with(user, ask_name)


@pytest.mark.asyncio
async def test_chat_reply_after_profile_prompt_updates_only_the_name() -> None:
    service = MessagingService()
    birthday = date(1990, 1, 1)
    user = User(
        id=33,
        wa_id="255700000233",
        name="Teacher",
        onboarding_state=enums.OnboardingState.completed,
        birthday=birthday,
        region="Dar es Salaam",
        school_name="Twiga School",
    )
    user_message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="  Neema  ",
    )
    profile_prompt = Message(
        user_id=user.id,
        role=enums.MessageRole.assistant,
        content="What should I call you?",
    )

    with (
        patch(
            "app.services.messaging_service.db.get_latest_user_message_by_role",
            AsyncMock(return_value=profile_prompt),
        ),
        patch(
            "app.services.messaging_service.db.update_user",
            AsyncMock(return_value=user),
        ) as mock_update_user,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(),
        ) as mock_generate_response,
    ):
        response = await service.handle_chat_message(user, user_message)

    assert response.status_code == 200
    assert user.name == "Neema"
    assert user.birthday == birthday
    assert user.region == "Dar es Salaam"
    assert user.school_name == "Twiga School"
    assert user.onboarding_state == enums.OnboardingState.completed
    mock_update_user.assert_awaited_once_with(user)
    mock_send_message.assert_awaited_once_with(
        user.wa_id, "Got it, I'll call you Neema."
    )
    mock_persist_visible.assert_awaited_once_with(user, "Got it, I'll call you Neema.")
    mock_generate_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_note_during_profile_keeps_the_next_name_as_a_rename() -> None:
    service = MessagingService()
    user = User(id=35, wa_id="255700000235", name="Teacher")
    ask_name = strings.get_string(StringCategory.SETTINGS, "ask_name")
    latest = {
        "message": Message(
            user_id=user.id,
            role=enums.MessageRole.assistant,
            content=ask_name,
        )
    }
    voice_message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content=None,
    )
    name_message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="Neema",
    )

    async def get_latest(user_id: int, role: enums.MessageRole) -> Message:
        return latest["message"]

    async def persist(
        persisted_user: User, content: str, source_chunk_ids: list[int] | None = None
    ) -> None:
        latest["message"] = Message(
            user_id=persisted_user.id,
            role=enums.MessageRole.assistant,
            content=content,
        )

    with (
        patch(
            "app.services.messaging_service.db.get_latest_user_message_by_role",
            side_effect=get_latest,
        ),
        patch(
            "app.services.messaging_service.db.update_user",
            AsyncMock(return_value=user),
        ) as mock_update_user,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ),
        patch.object(
            service,
            "_persist_visible_assistant_message",
            side_effect=persist,
        ),
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(),
        ) as mock_generate_response,
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        await service.handle_other_message(user, voice_message)
        response = await service.handle_chat_message(user, name_message)

    assert response.status_code == 200
    assert user.name == "Neema"
    assert latest["message"].content == "Got it, I'll call you Neema."
    mock_update_user.assert_awaited_once_with(user)
    mock_generate_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_overlapping_profile_replies_save_only_the_first_name() -> None:
    service = MessagingService()
    user = User(id=36, wa_id="255700000236", name="Teacher")
    ask_name = strings.get_string(StringCategory.SETTINGS, "ask_name")
    latest = {
        "message": Message(
            user_id=user.id,
            role=enums.MessageRole.assistant,
            content=ask_name,
        )
    }
    first_reply = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="Neema",
    )
    second_reply = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="Amina",
    )
    first_inside_update = asyncio.Event()
    release_update = asyncio.Event()

    async def get_latest(user_id: int, role: enums.MessageRole) -> Message:
        return latest["message"]

    async def persist(
        persisted_user: User, content: str, source_chunk_ids: list[int] | None = None
    ) -> None:
        latest["message"] = Message(
            user_id=persisted_user.id,
            role=enums.MessageRole.assistant,
            content=content,
        )

    async def update_user(updated_user: User) -> User:
        first_inside_update.set()
        await release_update.wait()
        return updated_user

    with (
        patch(
            "app.services.messaging_service.db.get_latest_user_message_by_role",
            side_effect=get_latest,
        ),
        patch(
            "app.services.messaging_service.db.update_user",
            side_effect=update_user,
        ) as mock_update_user,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ),
        patch.object(
            service,
            "_persist_visible_assistant_message",
            side_effect=persist,
        ),
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=BUFFERED_RESPONSE),
        ) as mock_generate_response,
    ):
        first_task = asyncio.create_task(service.handle_chat_message(user, first_reply))
        await asyncio.wait_for(first_inside_update.wait(), timeout=2)
        second_task = asyncio.create_task(
            service.handle_chat_message(user, second_reply)
        )
        await asyncio.sleep(0)
        release_update.set()
        first_response = await asyncio.wait_for(first_task, timeout=2)
        second_response = await asyncio.wait_for(second_task, timeout=2)

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert user.name == "Neema"
    mock_update_user.assert_awaited_once_with(user)
    mock_generate_response.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_chat_message_marks_final_response_as_hidden_and_persists_visible() -> (
    None
):
    service = MessagingService()
    user = User(id=1, wa_id="255700000000", name="Teacher")
    user_message = Message(
        user_id=1,
        role=enums.MessageRole.user,
        content="What is photosynthesis?",
    )
    final_message = Message(
        user_id=1,
        role=enums.MessageRole.assistant,
        content="Photosynthesis is how plants make food.",
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[final_message]),
        ),
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ) as mock_create_messages,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch("app.services.messaging_service.record_messages_generated"),
        patch(
            "app.services.messaging_service.looks_like_latex",
            return_value=False,
        ),
    ):
        response = await service.handle_chat_message(
            user=user,
            user_message=user_message,
        )

    assert response.status_code == 200
    assert final_message.is_present_in_conversation is False
    mock_create_messages.assert_awaited_once_with([final_message])
    mock_send_message.assert_awaited_once_with(user.wa_id, final_message.content)
    mock_persist_visible.assert_awaited_once_with(
        user=user, content=final_message.content, source_chunk_ids=None
    )


@pytest.mark.asyncio
async def test_handle_chat_message_persists_general_error_when_llm_returns_none() -> (
    None
):
    service = MessagingService()
    user = User(id=3, wa_id="255700000000", name="Teacher")
    user_message = Message(
        user_id=3,
        role=enums.MessageRole.user,
        content="Hi",
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=None),
        ),
        patch(
            "app.services.messaging_service.strings.get_string",
            return_value="Something went wrong.",
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch(
            "app.services.messaging_service.db.create_new_message_by_fields",
            AsyncMock(),
        ) as mock_create_message_by_fields,
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user,
            user_message=user_message,
        )

    assert response.status_code == 200
    mock_send_message.assert_awaited_once_with(user.wa_id, "Something went wrong.")
    assert mock_create_message_by_fields.await_args.kwargs == {
        "user_id": user.id,
        "role": enums.MessageRole.assistant,
        "content": "Something went wrong.",
        "is_present_in_conversation": True,
        "source_chunk_ids": None,
    }


@pytest.mark.asyncio
async def test_handle_chat_message_does_not_send_error_when_message_is_buffered() -> (
    None
):
    service = MessagingService()
    user = User(id=3, wa_id="255700000000", name="Teacher")
    user_message = Message(
        user_id=3,
        role=enums.MessageRole.user,
        content="Second quick message",
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=BUFFERED_RESPONSE),
        ),
        patch(
            "app.services.messaging_service.strings.get_string",
            return_value="Something went wrong.",
        ) as mock_get_string,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch(
            "app.services.messaging_service.db.create_new_message_by_fields",
            AsyncMock(),
        ) as mock_create_message_by_fields,
        patch(
            "app.services.messaging_service.record_messages_generated"
        ) as mock_record_messages_generated,
    ):
        response = await service.handle_chat_message(
            user=user,
            user_message=user_message,
        )

    assert response.status_code == 200
    mock_get_string.assert_not_called()
    mock_send_message.assert_not_awaited()
    mock_create_message_by_fields.assert_not_awaited()
    mock_record_messages_generated.assert_not_called()


@pytest.mark.asyncio
async def test_handle_chat_message_persists_tool_leakage_fallback_as_visible() -> None:
    service = MessagingService()
    user = User(id=4, wa_id="255700000123", name="Teacher")
    user_message = Message(
        user_id=4,
        role=enums.MessageRole.user,
        content="Tell me more",
    )
    leaked_message = Message(
        user_id=4,
        role=enums.MessageRole.assistant,
        content="I will use search_knowledge now.",
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[leaked_message]),
        ),
        patch(
            "app.services.messaging_service.strings.get_string",
            return_value="Tool leakage fallback",
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ) as mock_create_new_messages,
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_send_message.assert_awaited_once_with(user.wa_id, "Tool leakage fallback")
    persisted_messages = mock_create_new_messages.await_args.args[0]
    assert len(persisted_messages) == 2
    assert persisted_messages[1].content == "Tool leakage fallback"
    assert persisted_messages[1].is_present_in_conversation is True


@pytest.mark.asyncio
async def test_handle_other_message_persists_visible_error() -> None:
    service = MessagingService()
    user = User(id=9, wa_id="255700000555", name="Teacher")
    user_message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content=None,
    )

    with (
        patch(
            "app.services.messaging_service.strings.get_string",
            return_value="Unsupported message",
        ),
        patch(
            "app.services.messaging_service.db.create_new_message_by_fields",
            AsyncMock(),
        ) as mock_create_message_by_fields,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_other_message(user, user_message)

    assert response.status_code == 200
    assert mock_create_message_by_fields.await_args.kwargs == {
        "user_id": user.id,
        "role": enums.MessageRole.assistant,
        "content": "Unsupported message",
        "is_present_in_conversation": True,
        "source_chunk_ids": None,
    }
    mock_send_message.assert_awaited_once_with(
        wa_id=user.wa_id,
        message="Unsupported message",
    )


@pytest.mark.asyncio
async def test_handle_other_message_does_not_send_typing_indicator() -> None:
    service = MessagingService()
    user = User(id=10, wa_id="255700000556", name="Teacher")
    user_message = Message(
        user_id=user.id,
        role=enums.MessageRole.user,
        content="Audio file",
    )

    with (
        patch(
            "app.services.messaging_service.strings.get_string",
            return_value="Unsupported message",
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_read_receipt_with_typing_indicator",
            AsyncMock(),
        ) as mock_send_typing_indicator,
        patch(
            "app.services.messaging_service.db.create_new_message_by_fields",
            AsyncMock(),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_other_message(user, user_message)

    assert response.status_code == 200
    mock_send_typing_indicator.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_visible_assistant_message_skips_when_user_id_is_missing() -> (
    None
):
    service = MessagingService()
    user = User(id=None, wa_id="255700000999", name="Teacher")

    with patch(
        "app.services.messaging_service.db.create_new_message_by_fields",
        AsyncMock(),
    ) as mock_create_message_by_fields:
        await service._persist_visible_assistant_message(user, "Visible content")

    mock_create_message_by_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery_source", ["marker", "tool", "tool_with_wrong_marker"]
)
async def test_handle_chat_message_exam_delivery_sends_documents(
    delivery_source: str,
) -> None:
    service = MessagingService()
    user = User(id=11, wa_id="255700000101", name="Teacher")
    user_message = Message(
        user_id=11,
        role=enums.MessageRole.user,
        content="Create an exam",
    )
    exam_id = "b1740ac9-bfea-415f-8b3a-c7f06ee8c353"
    llm_content = (
        "Your exam is ready.\n"
        '{{TWIGA_EXAM_DELIVERY:{"exam_id":"b1740ac9-bfea-415f-8b3a-c7f06ee8c353"}}}'
    )
    if delivery_source == "tool":
        llm_content = "Your exam is ready: https://twiga.exams/invented-link"
    elif delivery_source == "tool_with_wrong_marker":
        llm_content = llm_content.replace(
            exam_id, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        )
    final_message = Message(
        user_id=11,
        role=enums.MessageRole.assistant,
        content=llm_content,
    )
    llm_responses = [final_message]
    if delivery_source != "marker":
        llm_responses.insert(
            0,
            Message(
                user_id=user.id,
                role=enums.MessageRole.tool,
                tool_name="generate_necta_style_exam",
                tool_call_id="exam-call",
                content=json.dumps(
                    {"message": "Exam generation successful.", "exam_id": exam_id}
                ),
            ),
        )

    artifacts = ExamPDFDeliveryDetails(
        exam_id=exam_id,
        exam_pdf_path=Path(f"outputs/exam_pdfs/exam_{exam_id}.pdf"),
        solution_pdf_path=Path(f"outputs/exam_pdfs/exam_{exam_id}_solution.pdf"),
        exam_pdf_ready=True,
        solution_pdf_ready=True,
        subject="Geography",
        topics=["Climate", "Weather"],
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=llm_responses),
        ),
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ) as mock_create_messages,
        patch(
            "app.services.messaging_service.exam_delivery_service.get_exam_delivery_details",
            AsyncMock(return_value=artifacts),
        ) as mock_get_details,
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(return_value=True),
        ) as mock_send_document,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ),
        patch("app.services.messaging_service.looks_like_latex", return_value=False),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_create_messages.assert_awaited_once_with(llm_responses)
    mock_get_details.assert_awaited_once_with(exam_id)
    assert final_message.content == llm_content
    assert mock_send_document.await_count == 2
    mock_send_message.assert_awaited_once_with(
        user.wa_id,
        "Here is your practice exam in Geography on topics: Climate, Weather.",
    )


@pytest.mark.asyncio
async def test_handle_chat_message_invalid_exam_marker_falls_back_to_clean_text() -> (
    None
):
    service = MessagingService()
    user = User(id=12, wa_id="255700000102", name="Teacher")
    user_message = Message(
        user_id=12,
        role=enums.MessageRole.user,
        content="Create an exam",
    )
    final_message = Message(
        user_id=12,
        role=enums.MessageRole.assistant,
        content='Here you go {{TWIGA_EXAM_DELIVERY:{"exam_id":"not-a-uuid"}}}',
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[final_message]),
        ),
        patch(
            "app.services.messaging_service.citation_service.render_citations",
            AsyncMock(
                return_value=CitationRenderResult(
                    marker_found=False,
                    rendered_content="Here you go",
                    ordered_chunk_ids=[],
                    valid_reference_count=0,
                    invalid_reference_count=0,
                )
            ),
        ),
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ),
        patch(
            "app.services.messaging_service.exam_delivery_service.get_exam_delivery_details",
            AsyncMock(),
        ) as mock_ensure_artifacts,
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(return_value=True),
        ) as mock_send_document,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ),
        patch("app.services.messaging_service.looks_like_latex", return_value=False),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_ensure_artifacts.assert_not_awaited()
    mock_send_document.assert_not_awaited()
    mock_send_message.assert_awaited_once_with(user.wa_id, "Here you go")


@pytest.mark.asyncio
async def test_handle_chat_message_rewrites_citation_markers_for_user_output() -> None:
    service = MessagingService()
    user = User(id=15, wa_id="255700000105", name="Teacher")
    user_message = Message(
        user_id=15,
        role=enums.MessageRole.user,
        content="Explain photosynthesis",
    )
    final_message = Message(
        user_id=15,
        role=enums.MessageRole.assistant,
        content=(
            "Plants make food using sunlight"
            '{{TWIGA_CITATION:{"chunk_id":501}}}, and chlorophyll helps capture light'
            '{{TWIGA_CITATION:{"chunk_id":502}}}.'
        ),
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[final_message]),
        ),
        patch(
            "app.services.messaging_service.citation_service.render_citations",
            AsyncMock(
                return_value=CitationRenderResult(
                    marker_found=True,
                    rendered_content=(
                        "Plants make food using sunlight [1], and chlorophyll helps capture light [2].\n\n"
                        "Sources:\n"
                        "[1] Book, page 1\n"
                        "[2] Book, page 2"
                    ),
                    ordered_chunk_ids=[501, 502],
                    valid_reference_count=2,
                    invalid_reference_count=0,
                )
            ),
        ),
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch("app.services.messaging_service.looks_like_latex", return_value=False),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user,
            user_message=user_message,
        )

    rendered_content = (
        "Plants make food using sunlight [1], and chlorophyll helps capture light [2].\n\n"
        "Sources:\n"
        "[1] Book, page 1\n"
        "[2] Book, page 2"
    )

    assert response.status_code == 200
    mock_send_message.assert_awaited_once_with(user.wa_id, rendered_content)
    mock_persist_visible.assert_awaited_once_with(
        user=user,
        content=rendered_content,
        source_chunk_ids=None,
    )


@pytest.mark.asyncio
async def test_handle_chat_message_exam_marker_partial_failure_appends_notice() -> None:
    service = MessagingService()
    user = User(id=13, wa_id="255700000103", name="Teacher")
    user_message = Message(
        user_id=13,
        role=enums.MessageRole.user,
        content="Create an exam",
    )
    exam_id = "b1740ac9-bfea-415f-8b3a-c7f06ee8c353"
    final_message = Message(
        user_id=13,
        role=enums.MessageRole.assistant,
        content=(
            "I have prepared your exam documents."
            '{{TWIGA_EXAM_DELIVERY:{"exam_id":"b1740ac9-bfea-415f-8b3a-c7f06ee8c353"}}}'
        ),
    )
    artifacts = ExamPDFDeliveryDetails(
        exam_id=exam_id,
        exam_pdf_path=Path(f"outputs/exam_pdfs/exam_{exam_id}.pdf"),
        solution_pdf_path=Path(f"outputs/exam_pdfs/exam_{exam_id}_solution.pdf"),
        exam_pdf_ready=True,
        solution_pdf_ready=True,
        subject="Geography",
        topics=["Climate", "Weather"],
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[final_message]),
        ),
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ),
        patch(
            "app.services.messaging_service.exam_delivery_service.get_exam_delivery_details",
            AsyncMock(return_value=artifacts),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(side_effect=[True, False]),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ),
        patch("app.services.messaging_service.looks_like_latex", return_value=False),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    sent_text = mock_send_message.await_args.args[1]
    assert sent_text == "Sorry, something went wrong in generating the exam solution."


@pytest.mark.asyncio
async def test_handle_chat_message_marker_only_skips_text_send_after_documents() -> (
    None
):
    service = MessagingService()
    user = User(id=14, wa_id="255700000104", name="Teacher")
    user_message = Message(
        user_id=14,
        role=enums.MessageRole.user,
        content="Create an exam",
    )
    exam_id = "b1740ac9-bfea-415f-8b3a-c7f06ee8c353"
    final_message = Message(
        user_id=14,
        role=enums.MessageRole.assistant,
        content='{{TWIGA_EXAM_DELIVERY:{"exam_id":"b1740ac9-bfea-415f-8b3a-c7f06ee8c353"}}}',
    )
    artifacts = ExamPDFDeliveryDetails(
        exam_id=exam_id,
        exam_pdf_path=Path(f"outputs/exam_pdfs/exam_{exam_id}.pdf"),
        solution_pdf_path=Path(f"outputs/exam_pdfs/exam_{exam_id}_solution.pdf"),
        exam_pdf_ready=True,
        solution_pdf_ready=True,
        subject="Geography",
        topics=["Climate", "Weather"],
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[final_message]),
        ),
        patch(
            "app.services.messaging_service.db.create_new_messages",
            AsyncMock(),
        ),
        patch(
            "app.services.messaging_service.exam_delivery_service.get_exam_delivery_details",
            AsyncMock(return_value=artifacts),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(side_effect=[True, True]),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_send_message.assert_awaited_once_with(
        user.wa_id,
        "Here is your practice exam in Geography on topics: Climate, Weather.",
    )


@pytest.mark.asyncio
async def test_handle_chat_message_sends_lesson_plan_pdf_from_successful_tool() -> None:
    service = MessagingService()
    user = User(id=21, wa_id="255700000201", name="Teacher")
    user_message = Message(
        user_id=21,
        role=enums.MessageRole.user,
        content="Create a geography lesson plan",
    )
    tool_message = Message(
        user_id=21,
        role=enums.MessageRole.tool,
        content=json.dumps(SAMPLE_LESSON_PLAN),
        tool_name="create_lesson_plan",
        tool_call_id="call_lesson_plan",
    )
    final_message = Message(
        user_id=21,
        role=enums.MessageRole.assistant,
        content="Here is your lesson plan with $d = vt$.",
    )
    rendered_paths: list[Path] = []

    def fake_render(plan, output_path) -> None:
        assert plan == SAMPLE_LESSON_PLAN
        path = Path(output_path)
        path.write_bytes(b"%PDF-1.4")
        rendered_paths.append(path)

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[tool_message, final_message]),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch(
            "app.services.messaging_service.render_lesson_plan_pdf",
            side_effect=fake_render,
        ) as mock_render,
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(return_value=True),
        ) as mock_send_document,
        patch(
            "app.services.messaging_service.whatsapp_client.send_image_message",
            AsyncMock(return_value=True),
        ) as mock_send_image,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch(
            "app.services.messaging_service.record_messages_generated"
        ) as mock_record_messages,
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_render.assert_called_once()
    mock_send_document.assert_awaited_once()
    send_document_kwargs = mock_send_document.await_args.kwargs
    assert send_document_kwargs["wa_id"] == user.wa_id
    assert send_document_kwargs["filename"] == "lesson_plan.pdf"
    mock_send_image.assert_not_awaited()
    mock_send_message.assert_not_awaited()
    mock_persist_visible.assert_awaited_once_with(
        user=user,
        content=format_lesson_plan_as_text(SAMPLE_LESSON_PLAN),
        source_chunk_ids=None,
    )
    mock_record_messages.assert_any_call("lesson_plan_pdf_sent")
    assert rendered_paths
    assert not rendered_paths[0].exists()


@pytest.mark.asyncio
async def test_handle_chat_message_failed_lesson_plan_tool_does_not_send_pdf() -> None:
    service = MessagingService()
    user = User(id=22, wa_id="255700000202", name="Teacher")
    user_message = Message(
        user_id=22,
        role=enums.MessageRole.user,
        content="Create a lesson plan",
    )
    tool_message = Message(
        user_id=22,
        role=enums.MessageRole.tool,
        content='{"error": "Failed to create lesson plan. Please try again."}',
        tool_name="create_lesson_plan",
        tool_call_id="call_lesson_plan",
    )
    final_message = Message(
        user_id=22,
        role=enums.MessageRole.assistant,
        content="Sorry, I could not create the lesson plan.",
    )

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[tool_message, final_message]),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch(
            "app.services.messaging_service.citation_service.render_citations",
            AsyncMock(
                return_value=CitationRenderResult(
                    marker_found=False,
                    rendered_content=final_message.content,
                    ordered_chunk_ids=[],
                    valid_reference_count=0,
                    invalid_reference_count=0,
                )
            ),
        ),
        patch(
            "app.services.messaging_service.render_lesson_plan_pdf",
        ) as mock_render,
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(),
        ) as mock_send_document,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ),
        patch("app.services.messaging_service.looks_like_latex", return_value=False),
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_render.assert_not_called()
    mock_send_document.assert_not_awaited()
    mock_send_message.assert_awaited_once_with(user.wa_id, final_message.content)


@pytest.mark.asyncio
async def test_handle_chat_message_lesson_plan_pdf_render_failure_falls_back_to_text() -> (
    None
):
    service = MessagingService()
    user = User(id=23, wa_id="255700000203", name="Teacher")
    user_message = Message(
        user_id=23,
        role=enums.MessageRole.user,
        content="Create a lesson plan",
    )
    tool_message = Message(
        user_id=23,
        role=enums.MessageRole.tool,
        content=json.dumps(SAMPLE_LESSON_PLAN),
        tool_name="create_lesson_plan",
        tool_call_id="call_lesson_plan",
    )
    final_message = Message(
        user_id=23,
        role=enums.MessageRole.assistant,
        content="Here is your lesson plan.",
    )
    expected_text = format_lesson_plan_as_text(SAMPLE_LESSON_PLAN)

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[tool_message, final_message]),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch(
            "app.services.messaging_service.render_lesson_plan_pdf",
            side_effect=RuntimeError("Tectonic failed"),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(),
        ) as mock_send_document,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch(
            "app.services.messaging_service.record_messages_generated"
        ) as mock_record_messages,
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_send_document.assert_not_awaited()
    mock_send_message.assert_awaited_once_with(user.wa_id, expected_text)
    mock_persist_visible.assert_awaited_once_with(
        user=user, content=expected_text, source_chunk_ids=None
    )
    mock_record_messages.assert_any_call("lesson_plan_pdf_render_failed")


@pytest.mark.asyncio
async def test_handle_chat_message_lesson_plan_pdf_send_failure_falls_back_to_text() -> (
    None
):
    service = MessagingService()
    user = User(id=24, wa_id="255700000204", name="Teacher")
    user_message = Message(
        user_id=24,
        role=enums.MessageRole.user,
        content="Create a lesson plan",
    )
    tool_message = Message(
        user_id=24,
        role=enums.MessageRole.tool,
        content=json.dumps(SAMPLE_LESSON_PLAN),
        tool_name="create_lesson_plan",
        tool_call_id="call_lesson_plan",
    )
    final_message = Message(
        user_id=24,
        role=enums.MessageRole.assistant,
        content="Here is your lesson plan.",
    )
    expected_text = format_lesson_plan_as_text(SAMPLE_LESSON_PLAN)
    rendered_paths: list[Path] = []

    def fake_render(plan, output_path) -> None:
        path = Path(output_path)
        path.write_bytes(b"%PDF-1.4")
        rendered_paths.append(path)

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=[tool_message, final_message]),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch(
            "app.services.messaging_service.render_lesson_plan_pdf",
            side_effect=fake_render,
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(return_value=False),
        ) as mock_send_document,
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service,
            "_persist_visible_assistant_message",
            AsyncMock(),
        ) as mock_persist_visible,
        patch(
            "app.services.messaging_service.record_messages_generated"
        ) as mock_record_messages,
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    mock_send_document.assert_awaited_once()
    mock_send_message.assert_awaited_once_with(user.wa_id, expected_text)
    mock_persist_visible.assert_awaited_once_with(
        user=user, content=expected_text, source_chunk_ids=None
    )
    mock_record_messages.assert_any_call("lesson_plan_pdf_send_failed")
    assert rendered_paths
    assert not rendered_paths[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "text",
        "citation",
        "latex_render_failure",
        "latex_image_failure",
        "exam",
        "exam_marker_only",
        "invalid_exam",
        "lesson_pdf",
        "lesson_render_failure",
        "lesson_send_failure",
    ],
)
async def test_accepted_response_persist_summary_send_order(
    monkeypatch, tmp_path, kind
):
    from app.clients.client_base import GeneratedResponse
    from app.services import messaging_service as mod
    from app.services.conversation_summary_service import (
        SummaryOutcome,
        SummaryRequestContext,
    )

    service = MessagingService()
    user = User(id=1, wa_id="one", name="Teacher")
    incoming = Message(
        id=1,
        user_id=1,
        role=enums.MessageRole.user,
        content="request",
        is_present_in_conversation=True,
    )
    context = SummaryRequestContext(1, (1,), (1,))
    events = []
    visible = []
    exam_id = "b1740ac9-bfea-415f-8b3a-c7f06ee8c353"
    text = "Visible answer"
    if kind == "citation":
        text = "Answer {{TWIGA_CITATION:123}}"
    if kind.startswith("latex"):
        text = "A formula $x=3$."
    if kind == "exam":
        text = 'Generated result. {{TWIGA_EXAM_DELIVERY:{"exam_id":"' + exam_id + '"}}}'
    if kind == "exam_marker_only":
        text = '{{TWIGA_EXAM_DELIVERY:{"exam_id":"' + exam_id + '"}}}'
    if kind == "invalid_exam":
        text = 'Clean fallback {{TWIGA_EXAM_DELIVERY:{"exam_id":"invalid"}}}'
    output = [
        Message(
            user_id=1,
            role=enums.MessageRole.assistant,
            content=text,
            source_chunk_ids=[123],
        )
    ]
    if kind.startswith("lesson"):
        output.insert(
            0,
            Message(
                user_id=1,
                role=enums.MessageRole.tool,
                tool_name="create_lesson_plan",
                content=json.dumps(SAMPLE_LESSON_PLAN),
            ),
        )
    monkeypatch.setattr(
        mod.agent_client,
        "generate_response",
        AsyncMock(return_value=GeneratedResponse(output, context)),
    )
    monkeypatch.setattr(mod.db, "create_new_messages", AsyncMock())

    async def persist(**kwargs):
        events.append("persist")
        visible.append(kwargs)
        return Message(
            id=100 + len(visible) - 1,
            user_id=1,
            role=enums.MessageRole.assistant,
            content=kwargs["content"],
            is_present_in_conversation=True,
        )

    async def summarize(request, result_ids):
        events.append("summary")
        assert request is context and result_ids == (100,)
        return SummaryOutcome.COMMITTED

    async def send_text(*args, **kwargs):
        events.append("text")
        return True

    async def send_document(**kwargs):
        events.append("document")
        return kind != "lesson_send_failure"

    async def send_image(**kwargs):
        events.append("image")
        return False

    monkeypatch.setattr(service, "_persist_visible_assistant_message", persist)
    hook = AsyncMock(side_effect=summarize)
    monkeypatch.setattr(mod.conversation_summary_service, "finalize", hook)
    monkeypatch.setattr(mod.whatsapp_client, "send_message", send_text)
    monkeypatch.setattr(mod.whatsapp_client, "send_document_message", send_document)
    monkeypatch.setattr(mod.whatsapp_client, "send_image_message", send_image)
    monkeypatch.setattr(
        service,
        "_handle_citations",
        AsyncMock(
            side_effect=lambda content=None, llm_content=None: (
                "Answer [1]"
                if kind == "citation"
                else (content if content is not None else llm_content)
            )
        ),
    )
    monkeypatch.setattr(mod, "prepare_latex_body", lambda text: text)
    image_path = tmp_path / "image.png"
    monkeypatch.setattr(
        mod,
        "text_to_images",
        lambda text: [str(image_path)] if kind == "latex_image_failure" else None,
    )

    def render(*args):
        return None

    if kind == "lesson_render_failure":

        def render(*args):
            raise RuntimeError("render failed")

    monkeypatch.setattr(mod, "render_lesson_plan_pdf", render)
    details = ExamPDFDeliveryDetails(
        exam_id,
        tmp_path / "exam.pdf",
        tmp_path / "solution.pdf",
        True,
        True,
        "Geography",
        ["Climate"],
    )
    monkeypatch.setattr(
        mod.exam_delivery_service,
        "get_exam_delivery_details",
        AsyncMock(return_value=details),
    )
    result = await service.handle_chat_message(user, incoming)
    assert result.status_code == 200
    assert events[:2] == ["persist", "summary"]
    assert any(e in ("text", "image", "document") for e in events[2:])
    assert hook.await_count == 1
    assert output[-1].is_present_in_conversation is False
    if kind.startswith("lesson"):
        assert len(visible) == 1
        assert visible[0]["content"] == format_lesson_plan_as_text(SAMPLE_LESSON_PLAN)
    elif kind in ("exam", "exam_marker_only"):
        assert len(visible) == 2  # Pre-send result, then actual post-send status.
        assert "TWIGA_EXAM_DELIVERY" not in visible[0]["content"]
        assert "Here is your practice exam" not in visible[0]["content"]
        assert events.index("document") < len(events) - 1
        if kind == "exam_marker_only":
            assert (
                exam_id in visible[0]["content"]
                and "Geography" in visible[0]["content"]
            )
    elif kind == "citation":
        assert visible[0]["content"] == "Answer [1]" and visible[0][
            "source_chunk_ids"
        ] == [123]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("timeout"),
        RuntimeError("model failure"),
        ValueError("tokenizer mapping"),
        RuntimeError("stale retry exhausted"),
        RuntimeError("db write failed"),
    ],
)
async def test_summary_hook_failure_never_blocks_already_persisted_reply(
    monkeypatch, failure
):
    from app.clients.client_base import GeneratedResponse
    from app.services import messaging_service as mod
    from app.services.conversation_summary_service import SummaryRequestContext

    service = MessagingService()
    user = User(id=1, wa_id="one", name="Teacher")
    incoming = Message(id=1, user_id=1, role=enums.MessageRole.user, content="request")
    final = Message(
        user_id=1, role=enums.MessageRole.assistant, content="Unchanged answer"
    )
    context = SummaryRequestContext(1, (1,), (1,))
    monkeypatch.setattr(
        mod.agent_client,
        "generate_response",
        AsyncMock(return_value=GeneratedResponse([final], context)),
    )
    monkeypatch.setattr(mod.db, "create_new_messages", AsyncMock())
    monkeypatch.setattr(
        service,
        "_persist_visible_assistant_message",
        AsyncMock(
            return_value=Message(id=100, user_id=1, role=enums.MessageRole.assistant)
        ),
    )
    monkeypatch.setattr(
        mod.conversation_summary_service, "finalize", AsyncMock(side_effect=failure)
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(mod.whatsapp_client, "send_message", send)
    result = await service.handle_chat_message(user, incoming)
    assert result.status_code == 200
    send.assert_awaited_once_with(user.wa_id, "Unchanged answer")


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, BUFFERED_RESPONSE, []])
async def test_unaccepted_outputs_never_run_summary_hook(monkeypatch, response):
    from app.services import messaging_service as mod

    service = MessagingService()
    user = User(id=1, wa_id="one", name="Teacher")
    monkeypatch.setattr(
        mod.agent_client, "generate_response", AsyncMock(return_value=response)
    )
    monkeypatch.setattr(service, "_persist_visible_assistant_message", AsyncMock())
    monkeypatch.setattr(mod.whatsapp_client, "send_message", AsyncMock())
    hook = AsyncMock()
    monkeypatch.setattr(mod.conversation_summary_service, "finalize", hook)
    await service.handle_chat_message(
        user, Message(user_id=1, role=enums.MessageRole.user, content="request")
    )
    hook.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["command", "tool_leakage", "missing_assistant"])
async def test_unrelated_or_rejected_results_do_not_run_summary(monkeypatch, case):
    from app.clients.client_base import GeneratedResponse
    from app.services import messaging_service as mod
    from app.services.conversation_summary_service import SummaryRequestContext

    service = MessagingService()
    user = User(id=1, wa_id="one", name="Teacher")
    hook = AsyncMock()
    monkeypatch.setattr(mod.conversation_summary_service, "finalize", hook)
    monkeypatch.setattr(mod.whatsapp_client, "send_message", AsyncMock())
    monkeypatch.setattr(service, "_persist_visible_assistant_message", AsyncMock())
    monkeypatch.setattr(mod.db, "create_new_messages", AsyncMock())
    if case == "command":
        await service._command_help(user)
    else:
        messages = (
            [
                Message(
                    user_id=1,
                    role=enums.MessageRole.assistant,
                    content="I will use create_lesson_plan now",
                )
            ]
            if case == "tool_leakage"
            else []
        )
        monkeypatch.setattr(
            mod.agent_client,
            "generate_response",
            AsyncMock(
                return_value=GeneratedResponse(
                    messages, SummaryRequestContext(1, (1,), (1,))
                )
            ),
        )
        await service.handle_chat_message(
            user, Message(user_id=1, role=enums.MessageRole.user, content="request")
        )
    hook.assert_not_called()


@pytest.mark.asyncio
async def test_visible_persistence_returns_the_durable_source_row(monkeypatch):
    from app.services import messaging_service as mod

    row = Message(
        id=123, user_id=1, role=enums.MessageRole.assistant, content="visible"
    )
    monkeypatch.setattr(
        mod.db, "create_new_message_by_fields", AsyncMock(return_value=row)
    )
    assert (
        await MessagingService()._persist_visible_assistant_message(
            User(id=1, wa_id="one"), "visible"
        )
        is row
    )


def _lesson_plan_with_homework_follow_up() -> dict:
    plan = json.loads(json.dumps(SAMPLE_LESSON_PLAN))
    plan["homework"].append("Would you like for this to be simpler?")
    return plan


def _lesson_messages(plan: dict, reply: str) -> list[Message]:
    return [
        Message(
            user_id=21,
            role=enums.MessageRole.tool,
            content=json.dumps(plan),
            tool_name="create_lesson_plan",
            tool_call_id="call_lesson_plan",
        ),
        Message(user_id=21, role=enums.MessageRole.assistant, content=reply),
    ]


async def _deliver_lesson_plan(
    service: MessagingService,
    llm_responses: list[Message],
    *,
    document_sent: bool = True,
    render_fails: bool = False,
) -> tuple[list[dict], list[str], AsyncMock, AsyncMock]:
    user = User(id=21, wa_id="255700000201", name="Teacher")
    user_message = Message(
        user_id=21,
        role=enums.MessageRole.user,
        content="Create a lesson plan",
    )
    rendered_plans: list[dict] = []

    def fake_render(plan, output_path) -> None:
        if render_fails:
            raise RuntimeError("render failed")
        rendered_plans.append(json.loads(json.dumps(plan)))
        Path(output_path).write_bytes(b"%PDF-1.4")

    with (
        patch(
            "app.services.messaging_service.agent_client.generate_response",
            AsyncMock(return_value=llm_responses),
        ),
        patch("app.services.messaging_service.db.create_new_messages", AsyncMock()),
        patch(
            "app.services.messaging_service.render_lesson_plan_pdf",
            side_effect=fake_render,
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_document_message",
            AsyncMock(return_value=document_sent),
        ),
        patch(
            "app.services.messaging_service.whatsapp_client.send_message",
            AsyncMock(return_value=True),
        ) as mock_send_message,
        patch.object(
            service, "_persist_visible_assistant_message", AsyncMock()
        ) as mock_persist_visible,
        patch("app.services.messaging_service.record_messages_generated"),
    ):
        response = await service.handle_chat_message(
            user=user, user_message=user_message
        )

    assert response.status_code == 200
    sent_texts = [call.args[1] for call in mock_send_message.await_args_list]
    persisted = [
        call.kwargs.get("content", call.args[1] if len(call.args) > 1 else None)
        for call in mock_persist_visible.await_args_list
    ]
    return rendered_plans, sent_texts, persisted, mock_send_message


FOLLOW_UP = "Would you like for this to be simpler?"


@pytest.mark.asyncio
async def test_lesson_plan_pdf_excludes_follow_up_and_sends_it_in_chat() -> None:
    service = MessagingService()
    rendered, sent, persisted, _ = await _deliver_lesson_plan(
        service,
        _lesson_messages(_lesson_plan_with_homework_follow_up(), "Here is your plan."),
    )

    assert rendered and FOLLOW_UP not in json.dumps(rendered[0])
    assert sent == [FOLLOW_UP]
    assert persisted == [format_lesson_plan_as_text(SAMPLE_LESSON_PLAN), FOLLOW_UP]


@pytest.mark.asyncio
async def test_lesson_plan_reply_follow_up_is_sent_after_pdf() -> None:
    service = MessagingService()
    rendered, sent, persisted, _ = await _deliver_lesson_plan(
        service, _lesson_messages(SAMPLE_LESSON_PLAN, FOLLOW_UP)
    )

    assert rendered == [SAMPLE_LESSON_PLAN]
    assert sent == [FOLLOW_UP]
    assert persisted[-1] == FOLLOW_UP


@pytest.mark.asyncio
async def test_lesson_plan_follow_up_is_sent_once_when_in_plan_and_reply() -> None:
    service = MessagingService()
    _, sent, _, _ = await _deliver_lesson_plan(
        service,
        _lesson_messages(_lesson_plan_with_homework_follow_up(), FOLLOW_UP),
    )

    assert sent == [FOLLOW_UP]


@pytest.mark.asyncio
async def test_lesson_plan_text_fallback_keeps_follow_up_separate() -> None:
    service = MessagingService()
    _, sent, persisted, _ = await _deliver_lesson_plan(
        service,
        _lesson_messages(_lesson_plan_with_homework_follow_up(), FOLLOW_UP),
        document_sent=False,
    )

    expected_text = format_lesson_plan_as_text(SAMPLE_LESSON_PLAN)
    assert sent == [expected_text, FOLLOW_UP]
    assert FOLLOW_UP not in sent[0]
    assert persisted == [expected_text, FOLLOW_UP]


@pytest.mark.asyncio
async def test_lesson_plan_render_failure_keeps_follow_up_separate() -> None:
    service = MessagingService()
    _, sent, _, _ = await _deliver_lesson_plan(
        service,
        _lesson_messages(SAMPLE_LESSON_PLAN, FOLLOW_UP),
        render_fails=True,
    )

    assert sent == [format_lesson_plan_as_text(SAMPLE_LESSON_PLAN), FOLLOW_UP]


@pytest.mark.asyncio
async def test_lesson_plan_without_follow_up_sends_no_chat_message() -> None:
    service = MessagingService()
    rendered, sent, persisted, _ = await _deliver_lesson_plan(
        service,
        _lesson_messages(SAMPLE_LESSON_PLAN, "Here is your lesson plan."),
    )

    assert rendered == [SAMPLE_LESSON_PLAN]
    assert sent == []
    assert persisted == [format_lesson_plan_as_text(SAMPLE_LESSON_PLAN)]
