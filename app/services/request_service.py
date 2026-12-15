import base64
import binascii
import json
import logging

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse

import app.database.db as db
import app.database.enums as enums
from app.clients.whatsapp_client import whatsapp_client
from app.config import settings
from app.database.models import User
from app.monitoring.metrics import record_whatsapp_event
from app.services.audio_transcription_service import audio_transcription_service
from app.services.state_service import state_client
from app.utils.whatsapp_utils import (
    RequestType,
    extract_message,
    extract_message_info,
    get_request_type,
    split_message_payloads,
)

logger = logging.getLogger(__name__)
_MAX_MOCK_AUDIO_BYTES = 16 * 1024 * 1024

# Only these states' handlers read the message text; registration, in-review and
# approved replies ignore it, so a paid transcription there would be wasted
_AUDIO_TRANSCRIBED_STATES = frozenset(
    {
        enums.UserState.onboarding,
        enums.UserState.active,
        enums.UserState.inactive,
    }
)


def _should_transcribe_audio(user: User | None) -> bool:
    return user is not None and user.state in _AUDIO_TRANSCRIBED_STATES


def _decode_mock_audio(audio_data: str) -> bytes:
    max_encoded_length = ((_MAX_MOCK_AUDIO_BYTES + 2) // 3) * 4
    if len(audio_data) > max_encoded_length:
        raise ValueError("Mock audio exceeds the 16 MB limit")
    try:
        audio = base64.b64decode(audio_data, validate=True)
    except binascii.Error as exc:
        raise ValueError("Mock audio is not valid base64") from exc
    if len(audio) > _MAX_MOCK_AUDIO_BYTES:
        raise ValueError("Mock audio exceeds the 16 MB limit")
    return audio


async def handle_request(request: Request) -> JSONResponse:
    """
    Handles HTTP requests to the 'webhooks' and 'flows' endpoints.
    """
    try:
        body = await request.json()

        # Classify at arrival: processing one image must not age out the next.
        requests = [
            (item, get_request_type(item)) for item in split_message_payloads(body)
        ]
        responses = []
        for item, request_type in requests:
            record_whatsapp_event(request_type.name.lower())
            logger.info("Received a request of type: %s", request_type)
            try:
                responses.append(await _dispatch_request(item, request_type))
            except Exception as exc:
                # One failed message must not silently discard the rest of a batch.
                responses.append(_internal_error_response(exc))
        return next((r for r in responses if r.status_code >= 400), responses[-1])
    except json.JSONDecodeError:
        record_whatsapp_event("invalid_json")
        logger.error("Failed to decode JSON")
        return JSONResponse(
            content={"status": "error", "message": "Invalid JSON provided"},
            status_code=400,
        )
    except Exception as e:
        return _internal_error_response(e)


def _internal_error_response(exc: Exception) -> JSONResponse:
    record_whatsapp_event("internal_error")
    logger.error("Unexpected error in webhook handler: %s", type(exc).__name__)
    return JSONResponse(
        content={"status": "error", "message": "Internal server error"},
        status_code=500,
    )


async def _dispatch_request(body: dict, request_type: RequestType) -> JSONResponse:
    match request_type:
        case RequestType.FLOW_EVENT:
            return whatsapp_client.handle_ignored_flow_webhook("event")
        case RequestType.MESSAGE_STATUS_UPDATE:
            return whatsapp_client.handle_status_update(body)
        case RequestType.FLOW_COMPLETE:
            return whatsapp_client.handle_ignored_flow_webhook("completion")
        case RequestType.INVALID_MESSAGE:
            return whatsapp_client.handle_invalid_message(body)
        case RequestType.OUTDATED:
            return whatsapp_client.handle_outdated_message(body)
        case RequestType.VALID_MESSAGE:
            return await handle_valid_message(body)
    raise ValueError("Invalid request type")


async def handle_valid_message(body: dict) -> JSONResponse:
    # Extract message information
    message_info = extract_message_info(body)
    message = message_info.get("message") or {}
    if message.get("type") == "audio":
        user = await db.get_user_by_waid(message_info["wa_id"])
        if user:
            rate_limit_response = await state_client._handle_rate_limiting(
                user, message_info["wa_id"]
            )
            if rate_limit_response:
                return rate_limit_response
            if user.state == enums.UserState.blocked:
                return await state_client.handle_blocked(user)
            message_info["prechecked_user"] = user

        media_id = message.get("audio", {}).get("id")
        if not media_id:
            return JSONResponse(
                content={"status": "error", "message": "Invalid audio message"},
                status_code=400,
            )
        if _should_transcribe_audio(user):
            message_content = await _transcribe_audio(message_info, media_id)
            if message_content is None:
                return JSONResponse(content={"status": "ok"}, status_code=200)
        else:
            logger.info(
                "Audio not transcribed: sender_state=%s",
                user.state.value if user else "unregistered",
            )
            # The unsupported-message marker, as for any other non-text message
            message_content = extract_message(message)
    else:
        message_content = extract_message(message)

    if not message_content:
        logger.warning("Empty message received")
        return JSONResponse(
            content={"status": "error", "message": "Invalid message"},
            status_code=400,
        )

    # Store extracted message content in message_info for use downstream
    message_info["extracted_content"] = message_content

    # Main message routing logic
    response = await handle_chat_message(message_info["wa_id"], message_info)
    transcription_metadata = message_info.get("transcription_metadata")
    if transcription_metadata:
        response.headers["X-Audio-Transcription-Provider"] = transcription_metadata[
            "provider"
        ]
        response.headers["X-Audio-Transcription-Model"] = transcription_metadata[
            "model"
        ]
        response.headers["X-Audio-Transcription-Latency-Ms"] = str(
            transcription_metadata["latency_ms"]
        )
    return response


async def _transcribe_audio(message_info: dict, media_id: str) -> str | None:
    """Return the transcript, or None after telling the teacher it failed."""
    try:
        audio_payload = message_info["message"].get("audio", {})
        inline_audio = audio_payload.get("data")
        if settings.mock_whatsapp and inline_audio:
            audio = _decode_mock_audio(inline_audio)
            mime_type = audio_payload.get("mime_type") or "audio/ogg"
        else:
            audio, mime_type = await whatsapp_client.download_media(media_id)
        transcription = await audio_transcription_service.transcribe(audio, mime_type)
    except (httpx.HTTPError, ValueError):
        logger.exception("Failed to transcribe inbound WhatsApp audio")
        await whatsapp_client.send_message(
            message_info["wa_id"],
            "Samahani, sikuweza kusoma ujumbe wako wa sauti. Tafadhali "
            "jaribu tena au utume ujumbe wa maandishi.",
        )
        return None
    message_info["transcription_metadata"] = {
        "provider": transcription.provider.value,
        "model": transcription.model,
        "latency_ms": transcription.latency_ms,
    }
    return transcription.text


async def handle_chat_message(phone_number: str, message_info: dict) -> JSONResponse:
    """Main entry point for handling all valid WhatsApp messages based on user state

    Fetch all data upfront with one method.
    All data is loaded while session is open, then used from memory.
    """

    # Fetch user with FULL data (one method does everything)
    user = message_info.pop("prechecked_user", None)
    sender_was_prechecked = user is not None
    if not user:
        user = await db.get_user_by_waid(phone_number)

    if not user:
        # New user - start registration/onboarding flow
        return await state_client.handle_new_user_registration(
            phone_number, message_info
        )

    if user.id is None:
        raise ValueError(
            "User ID is unexpectedly None after fetching user from database."
        )

    user_message = await db.create_new_message_by_fields(
        user_id=user.id,
        role=enums.MessageRole.user,
        content=message_info.get("extracted_content", ""),
        # Only the interpreted image text is eligible for conversation summaries.
        is_present_in_conversation=message_info.get("message", {}).get("type")
        != "image",
    )

    # Handle rate limiting
    if not sender_was_prechecked:
        rate_limit_response = await state_client._handle_rate_limiting(
            user, phone_number
        )
        if rate_limit_response:
            return rate_limit_response

    # Route based on user state
    match user.state:
        case enums.UserState.blocked:
            return await state_client.handle_blocked(user)

        case enums.UserState.in_review:
            return await state_client.handle_in_review_user(user)

        case enums.UserState.approved:
            # Users approved by dashboard - send welcome message and transition to onboarding
            # Send welcome message and move user to onboarding state
            welcome_response = await state_client.handle_new_approved_user(user)
            return welcome_response

        case enums.UserState.inactive:
            # Reactivate user
            reactivate_response = await state_client.handle_inactive_user(user)
            if reactivate_response.status_code != 200:
                return reactivate_response

            # Process their message
            return await state_client.handle_active(user, message_info, user_message)

        case enums.UserState.onboarding:
            # Message already persisted above
            return await state_client.handle_onboarding(
                user, message_info, user_message
            )

        case enums.UserState.active:
            return await state_client.handle_active(user, message_info, user_message)

        case _:
            logger.warning(f"Unknown user state: {user.state}")
            return JSONResponse(content={"status": "error"}, status_code=400)
