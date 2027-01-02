"""Per-user turn coordination across response generation and delivery (Issue #369).

Serializes chat and image turns for the same user from the start of message
handling until the reply has been persisted and sent, so a rapid follow-up
cannot overtake an in-flight reply while it is being saved or delivered.
Different users acquire independent locks and run concurrently.

When Redis is configured and available, a distributed Redis lock coordinates
turns across multiple application instances. When Redis is unavailable, the
coordinator falls back to the process-local per-user lock.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.exceptions import LockNotOwnedError, RedisError

from app.redis.engine import get_redis_client
from app.redis.redis_keys import RedisKeys

logger = logging.getLogger(__name__)

_DEFAULT_REDIS_LOCK_TIMEOUT_SECONDS = 180.0
_DEFAULT_REDIS_BLOCKING_TIMEOUT_SECONDS = 180.0


class UserTurnCoordinator:
    """Serialize full message-handling turns per user."""

    def __init__(
        self,
        *,
        redis_lock_timeout_seconds: float = _DEFAULT_REDIS_LOCK_TIMEOUT_SECONDS,
        redis_blocking_timeout_seconds: float = _DEFAULT_REDIS_BLOCKING_TIMEOUT_SECONDS,
    ) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        self._waiters: dict[int, int] = {}
        self._redis_lock_timeout_seconds = redis_lock_timeout_seconds
        self._redis_blocking_timeout_seconds = redis_blocking_timeout_seconds

    @asynccontextmanager
    async def user_turn(self, user_id: int | None) -> AsyncIterator[None]:
        """Hold the per-user turn lock for the full generate + save + send lifecycle."""
        if user_id is None:
            yield
            return

        local_lock = self._locks.get(user_id)
        if local_lock is None:
            local_lock = asyncio.Lock()
            self._locks[user_id] = local_lock
        self._waiters[user_id] = self._waiters.get(user_id, 0) + 1

        try:
            async with local_lock:
                async with self._redis_turn_lock(user_id):
                    yield
        finally:
            remaining = self._waiters.get(user_id, 1) - 1
            if remaining <= 0:
                self._waiters.pop(user_id, None)
                self._locks.pop(user_id, None)
            else:
                self._waiters[user_id] = remaining

    @asynccontextmanager
    async def _redis_turn_lock(self, user_id: int) -> AsyncIterator[None]:
        """Acquire a cross-instance Redis lock when Redis is available."""
        redis_client = get_redis_client()
        if redis_client is None:
            yield
            return

        lock_key = RedisKeys.USER_TURN_LOCK(user_id)
        distributed_lock = redis_client.lock(
            lock_key,
            timeout=self._redis_lock_timeout_seconds,
            blocking_timeout=self._redis_blocking_timeout_seconds,
        )
        acquired = False
        try:
            acquired = await distributed_lock.acquire(blocking=True)
            if not acquired:
                logger.warning(
                    "Timed out waiting for distributed turn lock for user %s; "
                    "continuing with local lock.",
                    user_id,
                )
        except RedisError as exc:
            logger.warning(
                "Redis turn lock acquire failed for user %s (%s); "
                "falling back to local lock.",
                user_id,
                type(exc).__name__,
            )

        try:
            yield
        finally:
            if acquired:
                try:
                    await distributed_lock.release()
                except (LockNotOwnedError, RedisError) as exc:
                    logger.warning(
                        "Redis turn lock release failed for user %s (%s).",
                        user_id,
                        type(exc).__name__,
                    )

    @property
    def active_lock_count(self) -> int:
        """Number of users currently holding or waiting on a local turn lock."""
        return len(self._locks)


user_turn_coordinator = UserTurnCoordinator()
