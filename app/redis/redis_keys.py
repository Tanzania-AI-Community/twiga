class RedisKeys:
    """Centralized Redis key patterns for the application"""

    @staticmethod
    def USER_RATE(phone_number: str) -> str:
        return f"rate:user:{phone_number}"

    @staticmethod
    def USER_TURN_LOCK(user_id: int) -> str:
        return f"turn_lock:user:{user_id}"

    GLOBAL_RATE = "rate:global"
