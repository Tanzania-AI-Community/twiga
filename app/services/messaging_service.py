import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path
from time import monotonic
from typing import Optional

from fastapi.responses import JSONResponse
from pydantic import ValidationError

import app.database.db as db
import app.database.enums as enums
import app.database.models as models
from app.clients.agent_client import agent_client
from app.clients.client_base import (
    BUFFERED_RESPONSE,
    BufferedResponse,
    GeneratedResponse,
    PreparationFailed,
)
from app.clients.image_interpreter import image_interpreter
from app.clients.whatsapp_client import DocumentType, ImageType, whatsapp_client
from app.config import image_input_settings, settings
from app.latex.latex_artifact_generator import (
    looks_like_latex,
    prepare_latex_body,
    text_to_images,
)
from app.models.image_models import ImageInputError, IncomingImage
from app.monitoring.metrics import record_messages_generated, track_messages
from app.services.citation_service import CitationRenderResult, citation_service
from app.services.conversation_summary_runtime import conversation_summary_service
from app.services.conversation_summary_service import SummaryRequestContext
from app.services.exam_delivery_service import (
    ExamDeliveryMarker,
    ExamPDFDeliveryDetails,
    exam_delivery_service,
)
from app.services.flows.flow_service import flow_client
from app.services.lesson_plan_follow_up import (
    extract_teacher_follow_up_from_reply,
    separate_teacher_follow_ups,
)
from app.services.lesson_plan_pdf_generation_service import render_lesson_plan_pdf
from app.services.onboarding_service import usable_display_name
from app.tools.registry import ToolName
from app.tools.tool_code.create_lesson_plan.main import format_lesson_plan_as_text
from app.utils.string_manager import StringCategory, strings


def _join_unique_follow_ups(follow_ups: list[str]) -> str | None:
    unique: list[str] = []
    seen: set[str] = set()
    for follow_up in follow_ups:
        key = " ".join(follow_up.split()).casefold()
        if key and key not in seen:
            seen.add(key)
            unique.append(follow_up.strip())
    return "\n\n".join(unique) if unique else None


class MessagingService:
    _TOOL_NAME_MARKERS = tuple(tool_name.value for tool_name in ToolName)
    _FAILED_IMAGE_CONTENT = "[photo could not be read]"

    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self._settings_handlers = {
            "classes and subjects": self._handle_classes_subjects_settings,
        }
        self._command_handlers = {
            "settings": self._command_settings,
            "help": self._command_help,
        }
        self._profile_rename_locks: dict[int, asyncio.Lock] = {}

    async def handle_settings_selection(
        self, user: models.User, message: models.Message
    ) -> JSONResponse:
        self.logger.debug(f"Handling interactive message with title: {message.content}")
        key = (message.content or "").strip().lower()
        if key in self._profile_settings_keys():
            handler = self._handle_personal_info_settings
        else:
            handler = self._settings_handlers.get(key)
        if handler is None:
            raise Exception(f"Unrecognized user reply: {message.content}")
        await handler(user)
        return JSONResponse(
            content={"status": "ok"},
            status_code=200,
        )

    def _profile_settings_key(self) -> str:
        return (
            strings.get_string(StringCategory.SETTINGS, "personal_info").strip().lower()
        )

    def _profile_settings_keys(self) -> set[str]:
        return {self._profile_settings_key(), "personal info"}

    def _profile_name_prompts(self) -> set[str]:
        return {
            strings.get_string(StringCategory.SETTINGS, "ask_name"),
            strings.get_string(StringCategory.ONBOARDING, "ask_name_retry"),
        }

    @track_messages("settings_flow_personal_info")
    async def _handle_personal_info_settings(self, user: models.User) -> None:
        self.logger.debug("Asking for the name to show on the teacher's profile")
        ask_name = strings.get_string(StringCategory.SETTINGS, "ask_name")
        await self._send_recorded_message(user, ask_name)

    def _profile_rename_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._profile_rename_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._profile_rename_locks[user_id] = lock
        return lock

    async def _save_profile_name_reply(
        self, user: models.User, user_message: models.Message
    ) -> bool:
        """Save a profile rename when the previous message asked for a name."""
        if user.id is None:
            return False

        async with self._profile_rename_lock(user.id):
            latest_assistant_message = await db.get_latest_user_message_by_role(
                user.id, enums.MessageRole.assistant
            )
            if (
                latest_assistant_message is None
                or latest_assistant_message.content not in self._profile_name_prompts()
            ):
                return False

            name = usable_display_name(user_message.content or "")
            if name is None:
                retry_message = strings.get_string(
                    StringCategory.ONBOARDING, "ask_name_retry"
                )
                await self._send_recorded_message(user, retry_message)
                return True

            user.name = name
            await db.update_user(user)
            confirmation = strings.get_template(
                StringCategory.SETTINGS, "name_updated", name=name
            )
            await self._persist_visible_assistant_message(user, confirmation)

        await whatsapp_client.send_message(user.wa_id, confirmation)
        return True

    @track_messages("settings_flow_classes_subjects")
    async def _handle_classes_subjects_settings(self, user: models.User) -> None:
        self.logger.debug("Sending update class and subject info flow")
        await flow_client.send_subjects_classes_flow(user)

    async def handle_command_message(
        self, user: models.User, message: models.Message
    ) -> JSONResponse:
        self.logger.debug(f"Handling command message: {message.content}")
        assert message.content is not None
        key = message.content.lower()
        handler = self._command_handlers.get(key, self._command_unknown)
        await handler(user)
        return JSONResponse(
            content={"status": "ok"},
            status_code=200,
        )

    @track_messages("command_settings")
    async def _command_settings(self, user: models.User) -> None:
        response_text = strings.get_string(StringCategory.SETTINGS, "intro")
        options = [
            strings.get_string(StringCategory.SETTINGS, "personal_info"),
            strings.get_string(StringCategory.SETTINGS, "class_subject_info"),
        ]
        await whatsapp_client.send_message(user.wa_id, response_text, options)
        await self._persist_visible_assistant_message(user, response_text)

    @track_messages("command_help")
    async def _command_help(self, user: models.User) -> None:
        response_text = strings.get_string(StringCategory.INFO, "help")
        if image_input_settings.image_input_enabled:
            response_text += "\n\n" + strings.get_string(
                StringCategory.INFO, "image_help"
            )
        await whatsapp_client.send_message(user.wa_id, response_text)
        await self._persist_visible_assistant_message(user, response_text)

    @track_messages("command_unknown")
    async def _command_unknown(self, user: models.User) -> None:
        response_text = strings.get_string(StringCategory.ERROR, "command_not_found")
        await whatsapp_client.send_message(user.wa_id, response_text)
        await self._persist_visible_assistant_message(user, response_text)

    async def handle_chat_message(
        self, user: models.User, user_message: models.Message
    ) -> JSONResponse:
        if await self._save_profile_name_reply(user, user_message):
            return JSONResponse(content={"status": "ok"}, status_code=200)

        return await self._generate_and_deliver(user, user_message)

    async def handle_image_message(
        self, user: models.User, user_message: models.Message, image_payload: dict
    ) -> JSONResponse:
        image_error: str | None = None

        async def prepare_image() -> str | None:
            nonlocal image_error
            image_error = await self._prepare_image_message(user_message, image_payload)
            return image_error

        # Read under the user's turn, so a text sent right after the photo waits for it
        llm_responses = await agent_client.generate_response(
            user=user, message=user_message, prepare=prepare_image
        )
        if image_error:
            # Sent before the reply to any text that arrived while the photo was read
            await self._send_image_error(user, image_error)
        if isinstance(llm_responses, PreparationFailed):
            return JSONResponse(content={"status": "ok"}, status_code=200)
        return await self._deliver_llm_responses(user, llm_responses)

    async def _prepare_image_message(
        self, user_message: models.Message, image_payload: dict
    ) -> str | None:
        """Save extracted text, or return the message key for a processing error."""
        error_key = None
        started = monotonic()
        try:
            content = await self._read_image_request(image_payload)
            await db.update_message(
                user_message, content=content, is_present_in_conversation=True
            )
        except ValidationError:
            error_key = "image_invalid"
        except ImageInputError as exc:
            error_key = exc.message_key
        except Exception as exc:
            # Provider/validation exceptions may embed raw request/response bodies.
            self.logger.warning("Image processing failed: %s", type(exc).__name__)
            error_key = "image_processing_failed"
        finally:
            self.logger.info(
                "Image stage=prepare result=%s elapsed_ms=%d",
                error_key or "ready",
                (monotonic() - started) * 1000,
            )
        if error_key:
            await self._hide_failed_image(user_message)
        return error_key

    async def _hide_failed_image(self, user_message: models.Message) -> None:
        """Keep the row for audit, but out of the agent's history."""
        try:
            await db.update_message(
                user_message,
                content=self._FAILED_IMAGE_CONTENT,
                is_present_in_conversation=False,
            )
        except Exception as exc:
            # The teacher still gets the image error; only the history stays stale
            self.logger.warning("Hiding failed image failed: %s", type(exc).__name__)

    async def _read_image_request(self, image_payload: dict) -> str:
        if not image_input_settings.image_input_enabled:
            raise ImageInputError("image_disabled")
        incoming = IncomingImage(
            media_id=image_payload.get("id", ""),
            caption=image_payload.get("caption") or "",
        )
        image = await whatsapp_client.download_image(incoming.media_id)
        interpretation = await image_interpreter.interpret(image, incoming.caption)
        if interpretation.readability != "clear":
            raise ImageInputError("image_unreadable")
        content = interpretation.to_request_text(incoming.caption)
        if len(content) > settings.message_character_limit:
            raise ImageInputError("image_too_complex")
        return content

    async def _send_image_error(
        self, user: models.User, error_key: str
    ) -> JSONResponse:
        text = strings.get_string(StringCategory.ERROR, error_key)
        await self._persist_visible_assistant_message(user, text)
        await whatsapp_client.send_message(user.wa_id, text)
        record_messages_generated(error_key)
        return JSONResponse(content={"status": "ok"}, status_code=200)

    async def _generate_and_deliver(
        self, user: models.User, user_message: models.Message
    ) -> JSONResponse:
        llm_responses = await agent_client.generate_response(
            user=user, message=user_message
        )
        return await self._deliver_llm_responses(user, llm_responses)

    async def _deliver_llm_responses(
        self,
        user: models.User,
        llm_responses: (
            GeneratedResponse | list[models.Message] | BufferedResponse | None
        ),
    ) -> JSONResponse:
        if llm_responses is BUFFERED_RESPONSE:
            return JSONResponse(content={"status": "ok"}, status_code=200)

        if not llm_responses:
            await self._handle_no_llm_response(user)
            return JSONResponse(content={"status": "ok"}, status_code=200)

        summary_context = None
        if isinstance(llm_responses, GeneratedResponse):
            summary_context = llm_responses.summary_context
            llm_responses = llm_responses.messages

        last_assistant_message = self._get_last_assistant_message(llm_responses)

        if not last_assistant_message:
            await self._handle_missing_assistant_message(user, llm_responses)
            return JSONResponse(content={"status": "ok"}, status_code=200)

        llm_content = last_assistant_message.content

        if llm_content is None:
            raise ValueError("LLM response content is unexpectedly None.")

        if self._are_the_tools_names_mentioned(llm_content):
            await self._handle_tool_leakage(user, llm_responses)
            return JSONResponse(content={"status": "ok"}, status_code=200)

        # NOTE: this changes llm_responses in-place, not very obvious
        last_assistant_message.is_present_in_conversation = False
        await db.create_new_messages(llm_responses)

        if self._should_handle_exam_delivery(llm_responses, llm_content):
            await self._handle_exam_delivery(
                user, llm_content, llm_responses, summary_context=summary_context
            )
            return JSONResponse(content={"status": "ok"}, status_code=200)

        if self._should_handle_lesson_plan_delivery(llm_responses):
            await self._handle_lesson_plan_delivery(
                user=user,
                llm_responses=llm_responses,
                assistant_reply=llm_content,
                summary_context=summary_context,
            )
            return JSONResponse(content={"status": "ok"}, status_code=200)

        llm_content = await self._handle_citations(
            llm_content=llm_content,
        )

        if self._is_response_in_latex(llm_content):
            await self._send_latex_response(
                user=user,
                llm_content=llm_content,
                source_chunk_ids=last_assistant_message.source_chunk_ids,
                summary_context=summary_context,
            )
            return JSONResponse(content={"status": "ok"}, status_code=200)

        self.logger.debug(f"Sending message to {user.wa_id}: {llm_content}")
        await self._finalize_visible_response(
            user=user,
            content=llm_content,
            source_chunk_ids=last_assistant_message.source_chunk_ids,
            summary_context=summary_context,
        )

        sent = await whatsapp_client.send_message(user.wa_id, llm_content)
        if sent:
            record_messages_generated("chat_response")

        return JSONResponse(content={"status": "ok"}, status_code=200)

    async def _handle_no_llm_response(self, user: models.User) -> None:
        err_message = strings.get_string(StringCategory.ERROR, "general")
        await whatsapp_client.send_message(user.wa_id, err_message)
        await self._persist_visible_assistant_message(user, err_message)
        record_messages_generated("chat_error")

    def _get_last_assistant_message(
        self, llm_responses: list[models.Message]
    ) -> models.Message | None:
        return next(
            (
                msg
                for msg in reversed(llm_responses)
                if msg.role == enums.MessageRole.assistant and msg.content
            ),
            None,
        )

    async def _handle_missing_assistant_message(
        self, user: models.User, llm_responses: list[models.Message]
    ) -> None:
        self.logger.warning(
            "No assistant response with content available; sending fallback."
        )

        fallback_error_text = strings.get_string(StringCategory.ERROR, "general")
        await whatsapp_client.send_message(user.wa_id, fallback_error_text)
        record_messages_generated("chat_error")

        error_message = models.Message.from_attributes(
            user_id=user.id,
            role=enums.MessageRole.assistant,
            content=fallback_error_text,
        )
        error_message.is_present_in_conversation = True

        messages_to_add = llm_responses + [error_message]
        await db.create_new_messages(messages_to_add)

    async def _handle_tool_leakage(
        self, user: models.User, llm_responses: list[models.Message]
    ) -> None:
        self.logger.warning(
            "Tool name leakage detected in LLM response; sending fallback message."
        )

        tool_leakage_message = strings.get_string(StringCategory.ERROR, "tool_leakage")
        await whatsapp_client.send_message(user.wa_id, tool_leakage_message)
        record_messages_generated("tool_names_mentioned_error")

        error_message = models.Message.from_attributes(
            user_id=user.id,
            role=enums.MessageRole.assistant,
            content=tool_leakage_message,
        )
        error_message.is_present_in_conversation = True

        messages_to_add = llm_responses + [error_message]
        await db.create_new_messages(messages_to_add)

    def _is_response_in_latex(self, llm_content: str) -> bool:
        return looks_like_latex(llm_content)

    async def _send_latex_response(
        self,
        user: models.User,
        llm_content: str,
        source_chunk_ids: list[int] | None = None,
        summary_context: SummaryRequestContext | None = None,
    ) -> None:
        self.logger.debug(f"Sending LaTeX response to {user.wa_id}: {llm_content}")

        await self._finalize_visible_response(
            user=user,
            content=llm_content,
            source_chunk_ids=source_chunk_ids,
            summary_context=summary_context,
        )

        prepared_latex_content = prepare_latex_body(llm_content)
        latex_document_paths = (
            text_to_images(prepared_latex_content)
            if prepared_latex_content is not None
            else None
        )

        if latex_document_paths:
            for page_index, image_path in enumerate(latex_document_paths):
                image_sent = await whatsapp_client.send_image_message(
                    wa_id=user.wa_id,
                    image_path=image_path,
                    img_type=ImageType.PNG,
                )
                if image_sent:
                    continue

                for unsent_image_path in latex_document_paths[page_index + 1 :]:
                    try:
                        Path(unsent_image_path).unlink(missing_ok=True)
                    except OSError as exc:
                        self.logger.warning(
                            "Failed to delete unsent LaTeX image %s: %s",
                            unsent_image_path,
                            exc,
                        )

                self.logger.warning(
                    "Falling back to plain text delivery; WhatsApp image send failed."
                )
                await whatsapp_client.send_message(user.wa_id, llm_content)
                record_messages_generated("chat_response_with_latex_image_fallback")
                return

            record_messages_generated("chat_response_with_latex_image")
            return

        else:
            self.logger.warning(
                "Falling back to plain text delivery; LaTeX render failed."
            )
            await whatsapp_client.send_message(user.wa_id, llm_content)
            record_messages_generated("chat_response_with_latex_image_fallback")

    def _are_the_tools_names_mentioned(self, message: str) -> bool:
        tool_names = self._TOOL_NAME_MARKERS
        if not tool_names:
            return False

        message_lower = message.lower()
        for tool_name in tool_names:
            if tool_name in message_lower:
                return True

        return False

    async def handle_other_message(
        self, user: models.User, user_message: models.Message
    ) -> JSONResponse:
        err_message = strings.get_string(StringCategory.ERROR, "unsupported_message")
        if user.id is not None:
            async with self._profile_rename_lock(user.id):
                if await self._profile_name_is_pending(user):
                    await self._send_unsupported_message(user, err_message)
                    ask_name = strings.get_string(StringCategory.SETTINGS, "ask_name")
                    await self._send_recorded_message(user, ask_name)
                    return JSONResponse(content={"status": "ok"}, status_code=200)

        await self._send_unsupported_message(user, err_message)
        return JSONResponse(
            content={"status": "ok"},
            status_code=200,
        )

    async def _send_unsupported_message(
        self, user: models.User, err_message: str
    ) -> None:
        await self._persist_visible_assistant_message(user, err_message)
        await whatsapp_client.send_message(wa_id=user.wa_id, message=err_message)
        record_messages_generated("unsupported_message")

    async def _profile_name_is_pending(self, user: models.User) -> bool:
        """True when the newest assistant message is still asking for a Profile name."""
        if user.id is None:
            return False

        latest_assistant_message = await db.get_latest_user_message_by_role(
            user.id, enums.MessageRole.assistant
        )
        return (
            latest_assistant_message is not None
            and latest_assistant_message.content in self._profile_name_prompts()
        )

    async def _send_recorded_message(self, user: models.User, content: str) -> bool:
        """Send a message and record it only when WhatsApp accepts the send."""
        sent = await whatsapp_client.send_message(user.wa_id, content)
        if not sent:
            return False

        await self._persist_visible_assistant_message(user, content)
        return True

    async def _persist_visible_assistant_message(
        self,
        user: models.User,
        content: str,
        source_chunk_ids: list[int] | None = None,
    ) -> models.Message | None:
        if user.id is None:
            self.logger.warning(
                "Skipping assistant message persistence for user without ID."
            )
            return

        return await db.create_new_message_by_fields(
            user_id=user.id,
            role=enums.MessageRole.assistant,
            content=content,
            source_chunk_ids=source_chunk_ids,
            is_present_in_conversation=True,
        )

    async def _finalize_visible_response(
        self,
        user: models.User,
        content: str,
        source_chunk_ids: list[int] | None = None,
        summary_context: SummaryRequestContext | None = None,
    ) -> models.Message | None:
        visible = await self._persist_visible_assistant_message(
            user=user,
            content=content,
            source_chunk_ids=source_chunk_ids,
        )
        if (
            summary_context is not None
            and visible is not None
            and visible.id is not None
        ):
            try:
                await conversation_summary_service.finalize(
                    summary_context, (visible.id,)
                )
            except Exception:
                # Also defend the delivery boundary against unexpected adapter errors.
                self.logger.exception(
                    "Soft summary hook failed user=%s; continuing delivery", user.id
                )
        return visible

    def _should_handle_exam_delivery(
        self, llm_responses: list[models.Message], llm_content: str
    ) -> bool:
        if self._has_an_exam_been_generated(llm_responses):
            return True

        delivery_marker: ExamDeliveryMarker = (
            exam_delivery_service.parse_delivery_marker(llm_content)
        )
        return delivery_marker.marker_found

    def _has_an_exam_been_generated(self, llm_responses: list[models.Message]) -> bool:
        exam_tool_name = ToolName.generate_necta_style_exam.value

        return any(
            msg.role == enums.MessageRole.tool and msg.tool_name == exam_tool_name
            for msg in llm_responses
        )

    def _should_handle_lesson_plan_delivery(
        self, llm_responses: list[models.Message]
    ) -> bool:
        return self._get_successful_lesson_plan(llm_responses) is not None

    def _get_successful_lesson_plan(
        self, llm_responses: list[models.Message]
    ) -> dict | None:
        tool_name = ToolName.create_lesson_plan.value
        for message in reversed(llm_responses):
            if message.role != enums.MessageRole.tool or message.tool_name != tool_name:
                continue
            content = (message.content or "").strip()
            if not content:
                continue
            try:
                payload = json.loads(content)
            except json.JSONDecodeError:
                self.logger.warning(
                    "Ignoring create_lesson_plan tool result that is not valid JSON."
                )
                continue
            if not isinstance(payload, dict) or payload.get("error"):
                continue
            return payload
        return None

    async def _handle_lesson_plan_delivery(
        self,
        user: models.User,
        llm_responses: list[models.Message],
        assistant_reply: str | None = None,
        summary_context: SummaryRequestContext | None = None,
    ) -> None:
        lesson_plan = self._get_successful_lesson_plan(llm_responses)
        if lesson_plan is None:
            self.logger.warning(
                "Lesson plan delivery requested, but no successful tool result was found."
            )
            return

        # Teacher-facing follow-ups belong in the chat, not in the printable plan.
        original_plan_text = format_lesson_plan_as_text(lesson_plan)
        lesson_plan, follow_ups = separate_teacher_follow_ups(lesson_plan)
        plan_text = format_lesson_plan_as_text(lesson_plan)
        reply_follow_up = extract_teacher_follow_up_from_reply(
            assistant_reply, plan_texts=(original_plan_text, plan_text)
        )
        if reply_follow_up:
            follow_ups.append(reply_follow_up)
        follow_up_text = _join_unique_follow_ups(follow_ups)

        await self._finalize_visible_response(
            user=user, content=plan_text, summary_context=summary_context
        )

        pdf_file_descriptor, pdf_path = tempfile.mkstemp(
            prefix="twiga_lesson_plan_", suffix=".pdf"
        )
        os.close(pdf_file_descriptor)
        pdf_sent = False

        try:
            try:
                render_lesson_plan_pdf(lesson_plan, pdf_path)
            except Exception as exc:
                self.logger.warning(
                    "Failed to render lesson plan PDF; falling back to text delivery. "
                    f"error={exc}"
                )
                record_messages_generated("lesson_plan_pdf_render_failed")
            else:
                pdf_sent = await whatsapp_client.send_document_message(
                    wa_id=user.wa_id,
                    document_path=pdf_path,
                    doc_type=DocumentType.PDF,
                    filename="lesson_plan.pdf",
                    delete_local_file=True,
                )
                if not pdf_sent:
                    self.logger.warning(
                        "Failed to send lesson plan PDF; falling back to text delivery."
                    )
                    record_messages_generated("lesson_plan_pdf_send_failed")
        finally:
            Path(pdf_path).unlink(missing_ok=True)

        if pdf_sent:
            record_messages_generated("lesson_plan_pdf_sent")
            record_messages_generated("chat_response")
        else:
            sent = await whatsapp_client.send_message(user.wa_id, plan_text)
            if sent:
                record_messages_generated("chat_response")

        if follow_up_text:
            await self._send_lesson_plan_follow_up(user, follow_up_text)

    async def _send_lesson_plan_follow_up(
        self, user: models.User, follow_up_text: str
    ) -> None:
        """Send the teacher-facing follow-up as its own chat message and record it."""
        sent = await whatsapp_client.send_message(user.wa_id, follow_up_text)
        if sent:
            await self._persist_visible_assistant_message(user, follow_up_text)
            record_messages_generated("chat_response")

    async def _handle_exam_delivery(
        self,
        user: models.User,
        llm_content: str,
        llm_responses: list[models.Message],
        summary_context: SummaryRequestContext | None = None,
    ) -> None:
        delivery_marker: ExamDeliveryMarker = (
            exam_delivery_service.resolve_delivery_marker(llm_content, llm_responses)
        )

        llm_content = (
            delivery_marker.cleaned_content
            if delivery_marker.marker_found
            else llm_content
        )

        if not delivery_marker.marker_found:
            self.logger.warning(
                "Exam generation tool call detected, but no exam delivery marker was found. "
                "Falling back to the LLM response content."
            )
            self.logger.debug(
                f"Final message content after processing delivery marker: {llm_content}"
            )

            if self._is_response_in_latex(llm_content):
                await self._send_latex_response(
                    user=user, llm_content=llm_content, summary_context=summary_context
                )
                return

            await self._finalize_visible_response(
                user=user, content=llm_content, summary_context=summary_context
            )
            await whatsapp_client.send_message(user.wa_id, llm_content)
            record_messages_generated("chat_response")
            return

        self.logger.info(
            f"Exam delivery marker detected. marker_valid={delivery_marker.marker_valid} "
            f"exam_id={delivery_marker.exam_id}"
        )

        if not delivery_marker.marker_valid:
            self.logger.warning(
                "Ignoring invalid exam delivery marker. Falling back to the cleaned LLM response content."
            )
            self.logger.debug(
                f"Final message content after processing delivery marker: {llm_content}"
            )

            if self._is_response_in_latex(llm_content):
                await self._send_latex_response(
                    user=user, llm_content=llm_content, summary_context=summary_context
                )
                return

            await self._finalize_visible_response(
                user=user, content=llm_content, summary_context=summary_context
            )
            await whatsapp_client.send_message(user.wa_id, llm_content)
            record_messages_generated("chat_response")
            return

        exam_send_failed = False
        solution_send_failed = False
        exam_subject: Optional[str] = None
        exam_topics: list[str] = []

        if delivery_marker.exam_id:
            exam_details: ExamPDFDeliveryDetails = (
                await exam_delivery_service.get_exam_delivery_details(
                    delivery_marker.exam_id
                )
            )
            exam_subject = exam_details.subject
            exam_topics = exam_details.topics

            if exam_details.errors:
                self.logger.warning(
                    f"Exam artifact preparation issues for exam_id={delivery_marker.exam_id}: "
                    f"{' | '.join(exam_details.errors)}"
                )

            result_text = await self._handle_citations(llm_content)
            if not result_text.strip():
                result_text = (
                    f"Generated exam {delivery_marker.exam_id}; "
                    f"subject: {exam_subject or 'unspecified'}; "
                    f"topics: {', '.join(exam_topics) or 'unspecified'}."
                )
            await self._finalize_visible_response(
                user=user,
                content=result_text,
                summary_context=summary_context,
            )

            if exam_details.exam_pdf_ready:
                exam_sent = await whatsapp_client.send_document_message(
                    wa_id=user.wa_id,
                    document_path=str(exam_details.exam_pdf_path),
                    doc_type=DocumentType.PDF,
                    filename=exam_details.exam_pdf_path.name,
                )
                if exam_sent:
                    record_messages_generated("exam_pdf_sent")
                else:
                    self.logger.warning(
                        f"Failed to send exam PDF for exam_id={delivery_marker.exam_id}."
                    )
                    record_messages_generated("exam_pdf_send_failed")
                    exam_send_failed = True
            else:
                self.logger.warning(
                    f"Exam PDF artifact not ready for exam_id={delivery_marker.exam_id}."
                )
                exam_send_failed = True

            if exam_details.solution_pdf_ready:
                solution_sent = await whatsapp_client.send_document_message(
                    wa_id=user.wa_id,
                    document_path=str(exam_details.solution_pdf_path),
                    doc_type=DocumentType.PDF,
                    filename=exam_details.solution_pdf_path.name,
                )
                if solution_sent:
                    record_messages_generated("solution_pdf_sent")
                else:
                    self.logger.warning(
                        f"Failed to send solution PDF for exam_id={delivery_marker.exam_id}."
                    )
                    record_messages_generated("solution_pdf_send_failed")
                    solution_send_failed = True
            else:
                self.logger.warning(
                    f"Solution PDF artifact not ready for exam_id={delivery_marker.exam_id}."
                )
                solution_send_failed = True
        else:
            self.logger.warning("Exam delivery marker is valid but exam_id is missing.")
            exam_send_failed = True
            solution_send_failed = True
            await self._finalize_visible_response(
                user=user,
                content=llm_content or "Exam generation returned no valid exam ID.",
                summary_context=summary_context,
            )

        exam_delivery_message = self._build_exam_delivery_message(
            subject=exam_subject,
            topics=exam_topics,
            exam_send_failed=exam_send_failed,
            solution_send_failed=solution_send_failed,
        )

        self.logger.debug(
            f"Final message content after processing delivery marker: {exam_delivery_message}"
        )

        if self._is_response_in_latex(exam_delivery_message):
            await self._send_latex_response(
                user=user, llm_content=exam_delivery_message
            )
            return

        await self._persist_visible_assistant_message(
            user=user, content=exam_delivery_message
        )
        await whatsapp_client.send_message(user.wa_id, exam_delivery_message)
        record_messages_generated("chat_response")

    def _build_exam_delivery_message(
        self,
        *,
        subject: Optional[str],
        topics: list[str],
        exam_send_failed: bool,
        solution_send_failed: bool,
    ) -> str:
        tool_name = ToolName.generate_necta_style_exam.value
        tool_strings = strings.get_category(StringCategory.TOOLS).get(tool_name)

        if not isinstance(tool_strings, dict):
            self.logger.error(
                f"Tool strings for '{tool_name}' must be a dictionary with delivery fields."
            )
            record_messages_generated("exam_delivery_string_error")
            return strings.get_string(StringCategory.ERROR, "general")

        def _delivery_message(field: str) -> str:
            value = tool_strings.get(field)
            record_messages_generated(f"exam_{field}")

            if isinstance(value, str):
                return value
            self.logger.error(
                f"Missing or invalid exam delivery field '{field}' in tool strings for '{tool_name}'."
            )
            return strings.get_string(StringCategory.ERROR, "general")

        if exam_send_failed and solution_send_failed:
            return _delivery_message("delivery_failed_exam_and_solution")

        if exam_send_failed:
            return _delivery_message("delivery_failed_exam")

        if solution_send_failed:
            return _delivery_message("delivery_failed_solution")

        subject_text = subject or "the requested subject"
        topics_text = ", ".join(topics) if topics else "the requested topics"

        return _delivery_message("delivery_success").format(
            subject=subject_text,
            topics=topics_text,
        )

    async def _handle_citations(self, llm_content: str) -> str:
        """
        Checks for citation markers in the LLM response content and renders them if found.
        """
        citation_result: CitationRenderResult = await citation_service.render_citations(
            llm_content
        )

        if not citation_result.marker_found:
            return llm_content

        self.logger.info(
            f"Citation marker detected. valid_marker_count={citation_result.valid_reference_count} "
            f"invalid_marker_count={citation_result.invalid_reference_count} "
            f"total_marker_count={citation_result.valid_reference_count + citation_result.invalid_reference_count} "
            f"unique_chunk_ids={len(citation_result.ordered_chunk_ids)}"
        )

        return citation_result.rendered_content


messaging_client = MessagingService()
