import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sqlalchemy import JSON, Integer, cast, func, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import selectinload
from sqlmodel import and_, delete, desc, exists, insert, or_, select
from sqlmodel.sql.expression import SelectOfScalar

import app.database.enums as enums
from app.database.engine import get_session
from app.database.enums import SubjectClassStatus
from app.database.models import (
    Chunk,
    Class,
    ClassResource,
    ConversationSummaryBatch,
    ConversationSummaryState,
    ExamGenerationReservation,
    GeneratedExam,
    Message,
    Resource,
    Subject,
    TeacherClass,
    User,
)
from app.utils import embedder

logger = logging.getLogger(__name__)

# Bounds each retrieved chunk before it reaches an LLM prompt; a few badly
# parsed chunks hold whole chapters (over 1 MB of text).
MAX_CHUNK_CONTENT_CHARS = 8000

# First key of pg_advisory_xact_lock(namespace, user_id), so these locks cannot
# collide with other advisory locks keyed by user id.
EXAM_RESERVATION_LOCK_NAMESPACE = 364


@dataclass(frozen=True)
class SummarySource:
    id: int
    role: enums.MessageRole
    content: str
    created_at: datetime


@dataclass(frozen=True)
class SummaryBatch:
    id: int
    sequence_number: int
    covered_message_ids: tuple[int, ...]
    first_message_at: datetime
    last_message_at: datetime
    summary_text: str
    token_count: int


@dataclass(frozen=True)
class ConversationSummarySnapshot:
    user_id: int
    version: int | None
    next_sequence_number: int
    older_history_summary: str
    token_count: int
    compacted_through_batch: int
    active_batches: tuple[SummaryBatch, ...]
    covered_message_ids: frozenset[int]
    pending_sources: tuple[SummarySource, ...]


@dataclass(frozen=True)
class RollupUpdate:
    compacted_sequences: tuple[int, ...]
    summary_text: str
    token_count: int


@dataclass(frozen=True)
class SummaryUpdate:
    user_id: int
    expected_version: int | None
    next_sequence_number: int
    covered_message_ids: tuple[int, ...]
    summary_text: str
    token_count: int
    rollup: RollupUpdate | None = None


class SummaryWriteResult(str, Enum):
    COMMITTED = "committed"
    STALE = "stale"


def is_summary_source_eligible(message: Message) -> bool:
    """Shared text-history contract for summary counting, selection and rendering."""
    return (
        message.is_present_in_conversation
        and message.role
        in (
            enums.MessageRole.system,
            enums.MessageRole.user,
            enums.MessageRole.assistant,
        )
        and not (message.role == enums.MessageRole.assistant and message.tool_calls)
        and not (message.content or "").startswith(("[FLOW_SENT]", "[FLOW_COMPLETED]"))
    )


async def get_conversation_summary_snapshot(
    user_id: int,
) -> ConversationSummarySnapshot:
    """Read detached context in one short PostgreSQL repeatable-read snapshot.

    Coverage is exact, including compacted batches. No session or ORM objects are
    returned, and the legacy ten-row history helper keeps its existing contract.
    """
    async with get_session() as session:
        await session.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        state = (
            await session.execute(
                select(ConversationSummaryState).where(
                    ConversationSummaryState.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        batches = list(
            (
                await session.execute(
                    select(ConversationSummaryBatch)
                    .where(ConversationSummaryBatch.user_id == user_id)
                    .order_by(ConversationSummaryBatch.sequence_number)
                )
            )
            .scalars()
            .all()
        )
        # Expand JSON on the server rather than creating one bind parameter for
        # every archived message. Ranges/maximum IDs cannot account for gaps.
        covered = select(
            cast(
                func.json_array_elements_text(
                    ConversationSummaryBatch.covered_message_ids
                ),
                Integer,
            )
        ).where(ConversationSummaryBatch.user_id == user_id)
        messages = (
            (
                await session.execute(
                    select(Message)
                    .where(
                        Message.user_id == user_id,
                        Message.is_present_in_conversation.is_(True),
                        Message.id.not_in(covered),
                    )
                    .order_by(Message.created_at, Message.id)
                )
            )
            .scalars()
            .all()
        )
        return ConversationSummarySnapshot(
            user_id=user_id,
            version=state.version if state else None,
            next_sequence_number=batches[-1].sequence_number + 1 if batches else 1,
            older_history_summary=state.older_history_summary if state else "",
            token_count=state.token_count if state else 0,
            compacted_through_batch=state.compacted_through_batch if state else 0,
            active_batches=tuple(
                SummaryBatch(
                    id=batch.id,
                    sequence_number=batch.sequence_number,
                    covered_message_ids=tuple(batch.covered_message_ids),
                    first_message_at=batch.first_message_at,
                    last_message_at=batch.last_message_at,
                    summary_text=batch.summary_text,
                    token_count=batch.token_count,
                )
                for batch in batches
                if not batch.is_compacted
            ),
            covered_message_ids=frozenset(
                i for batch in batches for i in batch.covered_message_ids
            ),
            pending_sources=tuple(
                SummarySource(
                    id=message.id,
                    role=message.role,
                    content=message.content or "",
                    created_at=message.created_at,
                )
                for message in messages
                if is_summary_source_eligible(message)
            ),
        )


async def commit_conversation_summary(candidate: SummaryUpdate) -> SummaryWriteResult:
    """CAS append and optional prefix compaction in one transaction; no LLM calls.

    Once the batch is stored, the original rows it covers are deleted in the
    same transaction, except scheduled messages and the newest assistant row
    (see ``_delete_summarized_sources``).

    Invalid plans raise ValueError; database failures propagate after rollback.
    Only an expected-version conflict returns STALE. Token counts must have been
    computed on the complete final text by the model-compatible service counter.
    """
    ids = candidate.covered_message_ids
    if (
        not ids
        or len(set(ids)) != len(ids)
        or any(type(i) is not int or i <= 0 for i in ids)
    ):
        raise ValueError("Coverage must contain distinct positive message IDs")
    if not candidate.summary_text.strip() or not 0 <= candidate.token_count <= 75000:
        raise ValueError("Invalid batch text or token budget")
    rollup = candidate.rollup
    if rollup and (
        not rollup.compacted_sequences
        or not rollup.summary_text.strip()
        or not 0 <= rollup.token_count <= 25000
    ):
        raise ValueError("Invalid rollup text, prefix or token budget")

    async with get_session() as session:
        # ON CONFLICT waits for a competing first writer, then returns no row.
        # A failed first append rolls this insertion back along with its batch.
        if candidate.expected_version is None:
            statement = (
                pg_insert(ConversationSummaryState)
                .values(user_id=candidate.user_id, version=1)
                .on_conflict_do_nothing(index_elements=["user_id"])
                .returning(ConversationSummaryState.user_id)
            )
        else:
            statement = (
                update(ConversationSummaryState)
                .where(
                    ConversationSummaryState.user_id == candidate.user_id,
                    ConversationSummaryState.version == candidate.expected_version,
                )
                .values(
                    version=ConversationSummaryState.version + 1,
                    updated_at=datetime.now(timezone.utc),
                )
                .returning(ConversationSummaryState.user_id)
            )
        if (await session.execute(statement)).scalar_one_or_none() is None:
            return SummaryWriteResult.STALE

        batches = list(
            (
                await session.execute(
                    select(ConversationSummaryBatch)
                    .where(ConversationSummaryBatch.user_id == candidate.user_id)
                    .order_by(ConversationSummaryBatch.sequence_number)
                )
            )
            .scalars()
            .all()
        )
        next_sequence = batches[-1].sequence_number + 1 if batches else 1
        if candidate.next_sequence_number != next_sequence:
            raise ValueError("Batch sequence does not match the locked state")
        covered = {i for batch in batches for i in batch.covered_message_ids}
        if covered.intersection(ids):
            raise ValueError("Source coverage overlaps a committed batch")
        # Pass coverage as one JSON value to avoid an unbounded expanding bind.
        selected_ids = select(
            cast(func.json_array_elements_text(cast(list(ids), JSON)), Integer)
        )
        messages = list(
            (
                await session.execute(
                    select(Message)
                    .where(
                        Message.user_id == candidate.user_id,
                        Message.id.in_(selected_ids),
                    )
                    .order_by(Message.created_at, Message.id)
                    # Lock the sources so they cannot change between validation
                    # and deletion of the summarized rows.
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if tuple(message.id for message in messages) != ids or not all(
            is_summary_source_eligible(message) for message in messages
        ):
            raise ValueError("Coverage must be eligible sources in timestamp/ID order")

        active = [batch for batch in batches if not batch.is_compacted]
        prefix = []
        if rollup:
            prefix = active[: len(rollup.compacted_sequences)]
            if tuple(
                batch.sequence_number for batch in prefix
            ) != rollup.compacted_sequences or len(prefix) > max(
                0, len(active) + 1 - 5
            ):
                raise ValueError(
                    "Compaction must be an older prefix retaining the latest five batches"
                )
        if (
            sum(batch.token_count for batch in active[len(prefix) :])
            + candidate.token_count
            > 75000
        ):
            raise ValueError("Active recent summary budget exceeded")

        for batch in prefix:
            batch.is_compacted = True
            batch.summary_text = ""
            batch.token_count = 0
        if rollup:
            await session.execute(
                update(ConversationSummaryState)
                .where(ConversationSummaryState.user_id == candidate.user_id)
                .values(
                    older_history_summary=rollup.summary_text,
                    token_count=rollup.token_count,
                    compacted_through_batch=prefix[-1].sequence_number,
                )
            )
        first, last = messages[0], messages[-1]
        session.add(
            ConversationSummaryBatch(
                user_id=candidate.user_id,
                sequence_number=next_sequence,
                first_message_id=first.id,
                last_message_id=last.id,
                first_message_at=first.created_at,
                last_message_at=last.created_at,
                covered_message_ids=list(ids),
                summary_text=candidate.summary_text,
                token_count=candidate.token_count,
            )
        )
        await session.flush()
        await _delete_summarized_sources(session, candidate.user_id, messages)
        await session.flush()
    return SummaryWriteResult.COMMITTED


async def _delete_summarized_sources(
    session, user_id: int, sources: list[Message]
) -> None:
    """Delete the original rows a newly stored batch summary replaces (Issue #383).

    Runs inside the summary transaction, so the batch and the deletion commit or
    roll back together. Two kinds of covered rows are kept because operational
    readers still depend on them:

    - scheduled messages (``cron_name`` set), such as reminders, whose latest
      timestamp drives the reminder cooldown;
    - the user's newest assistant row, which state, onboarding and profile
      checks read with ``get_latest_user_message_by_role``.
    """
    # get_latest_user_message_by_role orders by created_at only, so keep every
    # assistant row that shares the newest assistant timestamp.
    newest_assistant_at = (
        await session.execute(
            select(func.max(Message.created_at)).where(
                Message.user_id == user_id,
                Message.role == enums.MessageRole.assistant,
            )
        )
    ).scalar_one_or_none()
    deletable_ids = [
        source.id
        for source in sources
        if source.cron_name is None
        and not (
            source.role == enums.MessageRole.assistant
            and source.created_at == newest_assistant_at
        )
    ]
    if not deletable_ids:
        return

    delete_ids = select(
        cast(func.json_array_elements_text(cast(deletable_ids, JSON)), Integer)
    )
    deleted_ids = set(
        (
            await session.execute(
                delete(Message)
                .where(Message.user_id == user_id, Message.id.in_(delete_ids))
                .returning(Message.id)
            )
        )
        .scalars()
        .all()
    )
    if deleted_ids != set(deletable_ids):
        raise ValueError("Summarized source deletion did not match coverage")


# TODO: Add custom Exceptions for better error handling


def _parse_generated_at_utc(exam_json: dict) -> datetime | None:
    generation_trace = exam_json.get("generation_trace", {})
    generated_at_raw = generation_trace.get("generated_at_utc")

    if not isinstance(generated_at_raw, str) or not generated_at_raw.strip():
        return None

    timestamp = generated_at_raw.strip()
    if timestamp.endswith("Z"):
        timestamp = f"{timestamp[:-1]}+00:00"

    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        logger.warning(
            "Invalid generation_trace.generated_at_utc for exam_id=%s: %s",
            generation_trace.get("exam_id"),
            generated_at_raw,
        )
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def create_new_exam(
    exam_json: dict,
    class_id: int,
    subject: str,
    topics: list[str],
    user_id: int,
) -> GeneratedExam:
    generation_trace = exam_json.get("generation_trace", {})
    exam_id = generation_trace.get("exam_id")

    normalized_exam_id = exam_id.strip() if isinstance(exam_id, str) else None
    if not normalized_exam_id:
        raise ValueError(
            "Missing generation_trace.exam_id in exam JSON; cannot persist generated exam."
        )

    if not isinstance(class_id, int):
        raise ValueError("class_id must be an integer.")

    normalized_subject = subject.strip() if isinstance(subject, str) else None
    if not normalized_subject:
        raise ValueError("subject must be a non-empty string.")

    normalized_topics = [
        topic.strip() for topic in topics if isinstance(topic, str) and topic.strip()
    ]
    if not normalized_topics:
        raise ValueError("topics must contain at least one non-empty string.")

    if not isinstance(user_id, int):
        raise ValueError("user_id must be an integer.")

    generated_at_utc = _parse_generated_at_utc(exam_json)

    async with get_session() as session:
        try:
            statement = select(GeneratedExam).where(
                GeneratedExam.id == normalized_exam_id
            )
            result = await session.execute(statement)
            existing_exam = result.scalar_one_or_none()
            if existing_exam is not None:
                raise ValueError(
                    f"Exam with exam_id={normalized_exam_id} already exists."
                )

            generated_exam = GeneratedExam(
                id=normalized_exam_id,
                exam_json=exam_json,
                user_id=user_id,
                class_id=class_id,
                subject=normalized_subject,
                topics=normalized_topics,
                generated_at_utc=generated_at_utc,
            )

            session.add(generated_exam)
            await session.flush()
            return generated_exam
        except Exception as e:
            logger.error(
                "Failed to create generated exam %s: %s",
                normalized_exam_id,
                str(e),
            )
            raise Exception(f"Failed to create generated exam: {str(e)}")


async def get_exam_by_id(exam_id: str) -> GeneratedExam | None:
    if not isinstance(exam_id, str) or not exam_id.strip():
        raise ValueError("exam_id must be a non-empty string.")

    normalized_exam_id = exam_id.strip()

    async with get_session() as session:
        try:
            statement = select(GeneratedExam).where(
                GeneratedExam.id == normalized_exam_id
            )
            result = await session.execute(statement)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error("Failed to retrieve exam %s: %s", normalized_exam_id, str(e))
            raise Exception(f"Failed to retrieve exam: {str(e)}")


async def _lock_exam_reservations(session, user_id: int) -> None:
    """Serialise one user's reservations until the transaction ends, across workers."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :user_id)"),
        {"namespace": EXAM_RESERVATION_LOCK_NAMESPACE, "user_id": user_id},
    )


def _require_timezone_aware(**values: datetime) -> None:
    for name, value in values.items():
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware.")


def _is_active_pending_slot(pending_since: datetime):
    return and_(
        ExamGenerationReservation.status == enums.ExamReservationStatus.pending,
        ExamGenerationReservation.created_at >= pending_since,
    )


def _is_counted_slot(window_start: datetime, pending_since: datetime):
    """Slots counted against the limit: completed since `window_start`, and
    pending since `pending_since` (older pending ones belong to crashed runs)."""
    return or_(
        and_(
            ExamGenerationReservation.status == enums.ExamReservationStatus.completed,
            ExamGenerationReservation.created_at >= window_start,
        ),
        _is_active_pending_slot(pending_since),
    )


async def _check_exam_reservations(
    session,
    user_id: int,
    request_key: str,
    *,
    limit: int,
    window_start: datetime,
    pending_since: datetime,
    reuse_since: datetime,
) -> tuple[ExamGenerationReservation | None, bool]:
    """Return (same-request reservation, False) if one matches, else (None, slot_free).

    A same request matches when it completed since `reuse_since` or is still
    pending since `pending_since`.
    """
    Reservation = ExamGenerationReservation
    Status = enums.ExamReservationStatus

    same_request = await session.execute(
        select(Reservation)
        .where(
            Reservation.user_id == user_id,
            Reservation.request_key == request_key,
            or_(
                and_(
                    Reservation.status == Status.completed,
                    Reservation.exam_id.is_not(None),
                    Reservation.completed_at >= reuse_since,
                ),
                _is_active_pending_slot(pending_since),
            ),
        )
        .order_by(desc(Reservation.created_at))
        .limit(1)
    )
    existing = same_request.scalar_one_or_none()
    if existing is not None:
        return existing, False

    used = await session.execute(
        select(func.count())
        .select_from(Reservation)
        .where(
            Reservation.user_id == user_id,
            _is_counted_slot(window_start, pending_since),
        )
    )
    return None, used.scalar_one() < limit


async def reserve_exam_generation(
    user_id: int,
    request_key: str,
    *,
    limit: int,
    window_start: datetime,
    pending_since: datetime,
    reuse_since: datetime,
) -> tuple[ExamGenerationReservation | None, bool]:
    """Atomically return the user's matching reservation or take a new slot.

    Returns:
        (existing, False): the same request is reusable or still in progress.
        (new, True): a new pending reservation, taken under the limit.
        (None, False): the limit is reached.
    """
    _require_timezone_aware(
        window_start=window_start, pending_since=pending_since, reuse_since=reuse_since
    )

    async with get_session() as session:
        try:
            await _lock_exam_reservations(session, user_id)
            existing, slot_free = await _check_exam_reservations(
                session,
                user_id,
                request_key,
                limit=limit,
                window_start=window_start,
                pending_since=pending_since,
                reuse_since=reuse_since,
            )
            if not slot_free:
                return existing, False

            reservation = ExamGenerationReservation(
                user_id=user_id, request_key=request_key
            )
            session.add(reservation)
            await session.flush()
            return reservation, True
        except Exception as e:
            logger.error(
                "Failed to reserve exam generation for user %s: %s", user_id, e
            )
            raise Exception(f"Failed to reserve exam generation: {str(e)}")


async def preview_exam_generation(
    user_id: int,
    request_key: str,
    *,
    limit: int,
    window_start: datetime,
    pending_since: datetime,
    reuse_since: datetime,
) -> tuple[ExamGenerationReservation | None, bool]:
    """Read-only reserve_exam_generation: no lock, nothing written.

    Returns:
        (existing, False): the same request is reusable or still in progress.
        (None, True): a slot is free.
        (None, False): the limit is reached.
    """
    _require_timezone_aware(
        window_start=window_start, pending_since=pending_since, reuse_since=reuse_since
    )

    async with get_session() as session:
        try:
            return await _check_exam_reservations(
                session,
                user_id,
                request_key,
                limit=limit,
                window_start=window_start,
                pending_since=pending_since,
                reuse_since=reuse_since,
            )
        except Exception as e:
            logger.error(
                "Failed to preview exam generation for user %s: %s", user_id, e
            )
            raise Exception(f"Failed to preview exam generation: {str(e)}")


async def get_oldest_counted_exam_slot_at(
    user_id: int, *, window_start: datetime, pending_since: datetime
) -> datetime | None:
    """Creation time of the user's oldest slot still counted against the limit."""
    _require_timezone_aware(window_start=window_start, pending_since=pending_since)

    async with get_session() as session:
        try:
            result = await session.execute(
                select(func.min(ExamGenerationReservation.created_at)).where(
                    ExamGenerationReservation.user_id == user_id,
                    _is_counted_slot(window_start, pending_since),
                )
            )
            oldest = result.scalar_one()
        except Exception as e:
            logger.error("Failed to read exam slots for user %s: %s", user_id, e)
            raise Exception(f"Failed to read exam slots: {str(e)}")

    if oldest is not None and oldest.tzinfo is None:
        return oldest.replace(tzinfo=timezone.utc)
    return oldest


async def _update_exam_reservation(reservation_id: str, **values) -> None:
    async with get_session() as session:
        try:
            await session.execute(
                update(ExamGenerationReservation)
                .where(ExamGenerationReservation.id == reservation_id)
                .values(**values)
            )
        except Exception as e:
            logger.error("Failed to update exam reservation %s: %s", reservation_id, e)
            raise Exception(f"Failed to update exam reservation: {str(e)}")


async def mark_exam_reservation_completed(reservation_id: str, exam_id: str) -> None:
    await _update_exam_reservation(
        reservation_id,
        status=enums.ExamReservationStatus.completed,
        exam_id=exam_id,
        completed_at=datetime.now(timezone.utc),
    )


async def mark_exam_reservation_failed(reservation_id: str) -> None:
    await _update_exam_reservation(
        reservation_id, status=enums.ExamReservationStatus.failed
    )


async def get_user_by_waid(wa_id: str) -> User | None:
    """
    Get user by WhatsApp ID with FULL class hierarchy loaded.
    Always loads: User -> taught_classes -> class_ -> subject_

    This is the ONLY method to fetch users - it loads everything needed.
    All data is loaded while the session is open, then returned from memory.
    """
    async with get_session() as session:
        try:
            # Eagerly load full relationship chain: User -> TeacherClass -> Class -> Subject
            statement = (
                select(User)
                .where(User.wa_id == wa_id)
                .options(
                    selectinload(User.taught_classes)  # type: ignore
                    .selectinload(TeacherClass.class_)  # type: ignore
                    .selectinload(Class.subject_)  # type: ignore
                )
            )
            result = await session.execute(statement)
            user = result.scalar_one_or_none()

            # Access relationships to trigger loading while session is still open
            if user and user.taught_classes:
                for tc in user.taught_classes:
                    # Access attributes to ensure they're loaded
                    _ = tc.class_id
                    _ = tc.teacher_id

            return user
        except Exception as e:
            logger.error(f"Failed to query user {wa_id}: {str(e)}")
            raise Exception(f"Failed to query user: {str(e)}")


async def update_user(user: User) -> User:
    """
    Update any information about an existing user and return the updated user.
    """
    async with get_session() as session:
        try:
            # Add user to session and refresh to ensure we have latest data
            session.add(user)
            await session.commit()
            await session.refresh(user)
            logger.debug(f"Updated user {user.wa_id}: {user}")
            return user
        except Exception as e:
            logger.error(f"Failed to update user {user.wa_id}: {str(e)}")
            raise Exception(f"Failed to update user: {str(e)}")


async def get_user_message_history(
    user_id: int, limit: int = 10
) -> list[Message] | None:
    """Return the latest visible conversation messages in chronological order."""
    async with get_session() as session:
        try:
            # TODO: Make the database order this by default to reduce repeated operations
            statement = (
                select(Message)
                .where(
                    Message.user_id == user_id,
                    Message.is_present_in_conversation.is_(True),
                )
                .order_by(desc(Message.created_at))
                .limit(limit)
            )

            result = await session.execute(statement)
            messages = result.scalars().all()

            # If no visible messages are found, return None
            if not messages:
                logger.debug(f"No message history found for user {user_id}")
                return None

            # Convert to list and reverse to get chronological order (oldest first)
            return list(reversed(messages))

        except Exception as e:
            logger.error(
                f"Failed to retrieve message history for user {user_id}: {str(e)}"
            )
            raise Exception(f"Failed to retrieve message history: {str(e)}")


async def get_latest_user_message_by_role(
    user_id: int, role: enums.MessageRole
) -> Message | None:
    async with get_session() as session:
        try:
            statement = (
                select(Message)
                .where(and_(Message.user_id == user_id, Message.role == role))
                .order_by(desc(Message.created_at))
                .limit(1)
            )
            result = await session.execute(statement)
            return result.scalars().first()
        except Exception as e:
            logger.error(
                f"Failed to retrieve latest {role.value} message for user {user_id}: {str(e)}"
            )
            raise Exception(f"Failed to retrieve latest message: {str(e)}")


async def create_new_messages(messages: list[Message]) -> list[Message]:
    """Create messages without changing the users' activity timestamps. (e.g cronjobs reminders)"""
    if not messages:
        return []

    async with get_session() as session:
        try:
            session.add_all(messages)
            await session.flush()
            return messages
        except Exception as e:
            logger.error(
                f"Unexpected error creating messages for user {messages[0].user_id}: {str(e)}"
            )
            raise Exception(f"Failed to create messages: {str(e)}")


async def create_new_message(message: Message) -> Message:
    """
    Create a single message in the database and update user's last_message_at.
    """
    from datetime import datetime, timezone

    async with get_session() as session:
        try:
            # Add the message to the session
            session.add(message)

            # Update user's last_message_at timestamp
            if message.user_id:
                user_statement = select(User).where(User.id == message.user_id)
                user_result = await session.execute(user_statement)
                user = user_result.scalar_one_or_none()
                if user:
                    user.last_message_at = datetime.now(timezone.utc)
                    session.add(user)

            # Commit the transaction
            await session.commit()

            # Refresh the message to get its ID and other DB-populated fields
            await session.refresh(message)

            return message

        except Exception as e:
            logger.error(f"Error creating message for user {message.user_id}: {str(e)}")
            raise Exception(f"Failed to create message: {str(e)}")


async def update_message(
    message: Message,
    *,
    content: str | None = None,
    is_present_in_conversation: bool | None = None,
) -> None:
    """Update the given fields in the same history row, not a second message."""
    if message.id is None:
        raise ValueError("Cannot update an unpersisted message")
    values = {
        field: value
        for field, value in (
            ("content", content),
            ("is_present_in_conversation", is_present_in_conversation),
        )
        if value is not None
    }
    if not values:
        return
    async with get_session() as session:
        result = await session.execute(
            update(Message)
            .where(Message.id == message.id, Message.user_id == message.user_id)
            .values(**values)
        )
        if result.rowcount != 1:
            raise ValueError("Message no longer exists")
    for field, value in values.items():
        setattr(message, field, value)


async def create_new_message_by_fields(
    *,
    user_id: int,
    role: enums.MessageRole,
    content: str | None = None,
    source_chunk_ids: list[int] | None = None,
    is_present_in_conversation: bool = False,
    tool_calls: list[dict] | None = None,
    tool_call_id: str | None = None,
    tool_name: str | None = None,
    cron_name: enums.MessageCronName | None = None,
) -> Message:
    message = Message(
        user_id=user_id,
        role=role,
        content=content,
        source_chunk_ids=source_chunk_ids,
        is_present_in_conversation=is_present_in_conversation,
        tool_calls=tool_calls,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        cron_name=cron_name,
    )
    return await create_new_message(message)


async def vector_search(query: str, n_results: int, where: dict) -> list[Chunk]:
    try:
        query_vector = await asyncio.to_thread(embedder.get_embedding, query)
    except Exception as e:
        logger.error(f"Failed to get embedding for query {query}: {str(e)}")
        raise Exception(f"Failed to get embedding for query: {str(e)}")

    # Decode the where dict
    filters = []
    for key, value in where.items():
        if isinstance(value, list) and len(value) > 1:
            filters.append(getattr(Chunk, key).in_(value))
        elif isinstance(value, list) and len(value) == 1:
            filters.append(getattr(Chunk, key) == value[0])
        else:
            filters.append(getattr(Chunk, key) == value)

    async with get_session() as session:
        try:
            result = await session.execute(
                select(Chunk)
                .where(*filters)
                .order_by(Chunk.embedding.cosine_distance(query_vector))
                .limit(n_results)
            )
            chunks = list(result.scalars().all())
        except Exception as e:
            logger.error(f"Failed to search for knowledge: {str(e)}")
            raise Exception(f"Failed to search for knowledge: {str(e)}")

    # Truncate only after get_session() has committed and closed, so the
    # shortened text can never be flushed back to the chunks table.
    for chunk in chunks:
        if chunk.content and len(chunk.content) > MAX_CHUNK_CONTENT_CHARS:
            chunk.content = chunk.content[:MAX_CHUNK_CONTENT_CHARS]
    return chunks


async def read_subjects() -> list[Subject] | None:
    """
    Read all subject and its classes from the database.
    NOTE: This function uses eager loading so if you only need the subject object without classes loaded it might be better to make a new function
    """
    async with get_session() as session:
        try:
            # Use selectinload to eagerly load the subject_classes relationship
            statement = select(Subject).options(
                selectinload(Subject.subject_classes)  # type: ignore
            )  # type: ignore
            result = await session.execute(statement)
            return list(result.scalars().all())
        except Exception as e:
            raise Exception(f"Failed to read subjects: {str(e)}")


async def get_class_resources(class_id: int) -> list[int] | None:
    """
    Get all resource IDs accessible to a class.
    Uses a single optimized SQL query with proper indexing.
    """
    async with get_session() as session:
        try:
            # Use text() for a more efficient raw SQL query
            query = text(
                """
                SELECT DISTINCT resource_id
                FROM classes_resources
                WHERE class_id = :class_id
                """
            )

            result = await session.execute(query, {"class_id": class_id})
            resource_ids = [row[0] for row in result.fetchall()]

            if not resource_ids:
                logger.warning(f"No resources found for class {class_id}")
                return None

            logger.debug(f"Found resources {resource_ids} for class {class_id}")
            return resource_ids

        except Exception as e:
            logger.error(f"Failed to get resources for class {class_id}: {str(e)}")
            raise Exception(f"Failed to get class resources: {str(e)}")


async def get_user_resources(user: User) -> list[int] | None:
    """
    Get all resource IDs accessible to a user through their class assignments.
    Uses a single optimized SQL query with proper indexing.

    Args:
        user_id: The ID of the user to find resources for

    Returns:
        list[int]: List of resource IDs the user has access to

    Raises:
        Exception: If there's an error querying the database
    """
    async with get_session() as session:
        try:
            # Use text() for a more efficient raw SQL query
            query = text(
                """
                SELECT DISTINCT cr.resource_id
                FROM teachers_classes tc
                JOIN classes_resources cr ON tc.class_id = cr.class_id
                WHERE tc.teacher_id = :user_id
            """
            )

            result = await session.execute(query, {"user_id": user.id})
            resource_ids = [row[0] for row in result.fetchall()]

            if not resource_ids:
                logger.warning(f"No resources found for user {user.wa_id}")
                return None

            logger.debug(f"Found resources {resource_ids} for user {user.wa_id}")
            return resource_ids

        except Exception as e:
            logger.error(f"Failed to get resources for user {user.wa_id}: {str(e)}")
            raise Exception(f"Failed to get user resources: {str(e)}")


# async def read_subject(subject_id: int) -> Subject | None:
#     async with get_session() as session:
#         try:
#             statement = select(Subject).where(Subject.id == subject_id)
#             result = await session.execute(statement)
#             return result.scalar_one_or_none()
#         except Exception as e:
#             logger.error(f"Failed to read subject {subject_id}: {str(e)}")
#             raise Exception(f"Failed to read subject: {str(e)}")


async def read_subject(subject_id: int) -> Subject | None:
    """
    Read a subject and its classes from the database.
    NOTE: This function uses eager loading so if you only need the subject object without classes loaded it might be better to make a new function
    """
    async with get_session() as session:
        try:
            # Use selectinload to eagerly load the subject_classes relationship
            statement = (
                select(Subject)
                .options(selectinload(Subject.subject_classes))  # type: ignore
                .where(Subject.id == subject_id)
            )
            result = await session.execute(statement)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Failed to read subject {subject_id}: {str(e)}")
            raise Exception(f"Failed to read subject: {str(e)}")


async def read_subject_by_name(subject_name: str) -> Subject | None:
    async with get_session() as session:
        try:
            # Use selectinload to eagerly load the subject_classes relationship
            statement = (
                select(Subject)
                .options(selectinload(Subject.subject_classes))  # type: ignore
                .where(Subject.name == subject_name)
            )
            result = await session.execute(statement)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Failed to read subject {subject_name}: {str(e)}")
            raise Exception(f"Failed to read subject: {str(e)}")


async def read_resource_by_name(resource_name: str) -> Resource | None:
    async with get_session() as session:
        try:
            # Use selectinload to eagerly load the subject_classes relationship
            statement = select(Resource).where(Resource.name == resource_name)
            result = await session.execute(statement)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Failed to read resource {resource_name}: {str(e)}")
            raise Exception(f"Failed to read resource: {str(e)}")


async def read_class_by_subject_id_grade_level_and_status(
    subject_id: int,
    grade_level: str,
    status: str,
) -> Class | None:
    async with get_session() as session:
        filters = [
            Class.grade_level == enums.GradeLevel(grade_level),
            Class.status == SubjectClassStatus(status),
            Class.subject_id == subject_id,
        ]

        try:
            # Use selectinload to eagerly load the subject_classes relationship
            statement = (
                select(Class)
                # .options(selectinload(Subject.subject_classes))  # type: ignore
                .where(*filters)
            )
            result = await session.execute(statement)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(
                f"Failed to read class from subject_id={subject_id}, grade_level={grade_level} and status={status}: {str(e)}"
            )
            raise Exception(f"Failed to read subject: {str(e)}")


async def does_class_resource_rel_exist(class_id: int, resource_id: int) -> bool:
    async with get_session() as session:
        filters = [
            ClassResource.class_id == class_id,
            ClassResource.resource_id == resource_id,
        ]

        try:
            # Use selectinload to eagerly load the subject_classes relationship
            statement = select(ClassResource).where(*filters)
            result = await session.execute(statement)
            return result.scalar_one_or_none() is not None

        except Exception as e:
            logger.error(
                f"Failed to verify relation from class_id={class_id} and resource_id={resource_id}: {str(e)}"
            )
            raise Exception(f"Failed to read relation: {str(e)}")


async def read_classes(class_ids: list[int]) -> list[Class] | None:
    async with get_session() as session:
        try:
            statement = select(Class).where(Class.id.in_(class_ids))  # type: ignore
            result = await session.execute(statement)
            return list(result.scalars().all())
        except Exception as e:
            logger.error(f"Failed to read classes {class_ids}: {str(e)}")
            raise Exception(f"Failed to read classes: {str(e)}")


async def get_class_ids_from_class_info(
    class_info: dict[str, list[str]],
) -> list[int] | None:
    """
    Get class IDs from a class_info dictionary structure in a single query

    Args:
        class_info: Dictionary mapping subject names to lists of grade levels
        Example: {"geography": ["os2"], "mathematics": ["os1", "os2"]}

    Returns:
        List of class IDs matching the subject-grade combinations
    """
    async with get_session() as session:
        # Build conditions for each subject and its grade levels
        conditions = [
            and_(Subject.name == subject_name, Class.grade_level.in_(grade_levels))  # type: ignore
            for subject_name, grade_levels in class_info.items()
        ]

        query = (
            select(Class.id)
            .join(Subject, Class.subject_id == Subject.id)  # type: ignore
            .where(or_(*conditions), Class.status == SubjectClassStatus.active)
        )

        result = await session.execute(query)
        if not result:
            logger.warning(f"No classes found for class info: {class_info}")
            return None

        return [row[0] for row in result]


async def assign_teacher_to_classes(
    user: User, class_ids: list[int], subject_id: int | None = None
):
    """
    Assign a teacher to a list of classes by creating teacher-class relationships.
    If subject_id is provided, only replaces classes with that subject_id.
    Otherwise replaces all teacher-class relationships.
    """
    async with get_session() as session:
        try:
            # Construct delete query based on subject_id
            delete_query = delete(TeacherClass).where(
                TeacherClass.teacher_id == user.id  # type: ignore
            )

            if subject_id is not None:
                # Join with Class table to filter by subject_id
                delete_query = delete_query.where(
                    exists().where(
                        and_(
                            Class.id == TeacherClass.class_id,
                            Class.subject_id == subject_id,
                        )
                    )
                )

            # Delete existing relationships
            await session.execute(delete_query)

            # Bulk insert new relationships
            if class_ids:
                values = [
                    {"teacher_id": user.id, "class_id": class_id}
                    for class_id in class_ids
                ]
                await session.execute(insert(TeacherClass), values)
            else:
                logger.warning(f"No classes to assign for teacher {user.wa_id}")

        except Exception as e:
            logger.error(
                f"Failed to assign teacher {user.wa_id} to classes {class_ids}: {str(e)}"
            )
            raise Exception(f"Failed to assign teacher to classes: {str(e)}")


async def _fetch_users(statement: SelectOfScalar[User]) -> list[User]:
    async with get_session() as session:
        result = await session.execute(statement)
        return list(result.scalars().all())


def _build_users_by_state_statement(
    state: enums.UserState,
) -> SelectOfScalar[User]:
    return select(User).where(User.state == state)


def _build_users_to_mark_inactive_statement(
    inactive_before: datetime,
) -> SelectOfScalar[User]:
    return select(User).where(
        and_(
            User.state == enums.UserState.active,
            or_(
                User.last_message_at.is_(None),
                User.last_message_at < inactive_before,
            ),
        )
    )


def _build_reminder_history_subquery(
    reminder_cron_name: enums.MessageCronName,
):
    return (
        select(
            Message.user_id.label("user_id"),
            func.max(Message.created_at).label("last_reminder_at"),
        )
        .where(
            and_(
                Message.role == enums.MessageRole.assistant,
                Message.cron_name == reminder_cron_name,
            )
        )
        .group_by(Message.user_id)
        .subquery()
    )


def _build_users_for_reminder_statement(
    inactive_before: datetime,
    cooldown_before: datetime,
) -> SelectOfScalar[User]:
    reminder_history = _build_reminder_history_subquery(
        enums.MessageCronName.send_reminder_messages_cron
    )

    return (
        select(User)
        .outerjoin(
            reminder_history,
            User.id == reminder_history.c.user_id,
        )
        .where(
            and_(
                User.state.in_(
                    [
                        enums.UserState.active,
                        enums.UserState.inactive,
                        enums.UserState.onboarding,
                    ]
                ),
                User.last_message_at.is_not(None),
                User.last_message_at < inactive_before,
                or_(
                    reminder_history.c.last_reminder_at.is_(None),
                    reminder_history.c.last_reminder_at < cooldown_before,
                ),
            )
        )
    )


async def get_users_by_state(state: enums.UserState) -> list[User]:
    """
    Get all users with a specific state.

    Args:
        state: The UserState to filter by

    Returns:
        list[User]: List of users with the specified state
    """
    try:
        statement = _build_users_by_state_statement(state)
        return await _fetch_users(statement)
    except Exception as e:
        logger.error(f"Failed to query users by state {state}: {str(e)}")
        raise Exception(f"Failed to query users by state: {str(e)}")


async def get_users_to_mark_inactive(hours_threshold: int) -> list[User]:
    """
    Get active users who haven't sent or received messages in the specified hours.

    Args:
        hours_threshold: Number of hours after which a user is considered inactive

    Returns:
        list[User]: List of active users who should be marked as inactive
    """
    try:
        inactive_before = datetime.now(timezone.utc) - timedelta(hours=hours_threshold)
        statement = _build_users_to_mark_inactive_statement(inactive_before)
        return await _fetch_users(statement)
    except Exception as e:
        logger.error(
            f"Failed to query inactive users with threshold {hours_threshold}h: {str(e)}"
        )
        raise Exception(f"Failed to query inactive users: {str(e)}")


async def get_users_for_reminder(
    inactivity_days: int,
    reminder_cooldown_days: int,
) -> list[User]:
    """
    Get users eligible for reminder messages.

    A user is eligible when:
    - Their state is active, inactive or onboarding
    - They have a non-null last_message_at timestamp
    - Their last_message_at is older than inactivity_days
    - They have not received a reminder in the last reminder_cooldown_days

    Reminder messages are tracked by assistant messages with
    cron_name == "send_reminder_messages_cron".
    """
    try:
        now = datetime.now(timezone.utc)
        inactive_before = now - timedelta(days=inactivity_days)
        cooldown_before = now - timedelta(days=reminder_cooldown_days)
        statement = _build_users_for_reminder_statement(
            inactive_before,
            cooldown_before,
        )
        return await _fetch_users(statement)
    except Exception as e:
        logger.error(
            "Failed to query users for reminders (inactivity_days=%s, reminder_cooldown_days=%s): %s",
            inactivity_days,
            reminder_cooldown_days,
            str(e),
        )
        raise Exception(f"Failed to query users for reminders: {str(e)}")
