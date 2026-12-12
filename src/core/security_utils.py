# Security utilities for input sanitization, validation, and rate limiting.

import os
import time
from collections import defaultdict, deque
from typing import Any, Dict, Optional
import bleach
from core.logger_config import logger, security_logger

MAX_USERS = int(os.getenv('MAX_USERS', '100'))
RATE_LIMIT_REQUESTS = int(os.getenv('RATE_LIMIT_REQUESTS', '120'))
RATE_LIMIT_WINDOW = int(os.getenv('RATE_LIMIT_WINDOW', '60'))


class SecurityException(Exception):
    # Custom exception that avoids exposing internal details to users.

    def __init__(self, user_message: str, internal_details: Optional[str] = None):
        self.user_message = user_message
        self.internal_details = internal_details
        super().__init__(user_message)
        if internal_details: logger.error(f"Security error internal details: {internal_details}")


class RateLimiter:
    # Per-user sliding window rate limiter tuned for fast flashcard review bursts.

    def __init__(self, max_requests: int = RATE_LIMIT_REQUESTS, window_seconds: int = RATE_LIMIT_WINDOW):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: Dict[int, deque] = defaultdict(deque)

    def is_allowed(self, user_id: int) -> bool:
        # Check if user is within configured sliding window limits.
        now = time.time()
        user_requests = self.requests[user_id]
        while user_requests and user_requests[0] <= now - self.window_seconds:
            user_requests.popleft()
        if len(user_requests) >= self.max_requests:
            security_logger.log_rate_limit(user_id, "general")
            return False
        user_requests.append(now)
        return True

    def get_remaining_time(self, user_id: int) -> int:
        # Return remaining seconds until oldest tracked request expires.
        if not self.requests[user_id]: return 0
        remaining = self.window_seconds - (time.time() - self.requests[user_id][0])
        return max(0, int(remaining))


class InputValidator:
    # Input validation and sanitization helpers.

    @staticmethod
    def sanitize_text(text: str, max_length: int = 1000) -> str:
        # Strip HTML tags, remove control characters, and enforce max length.
        if not text: return ""
        if len(text) > max_length:
            text = text[:max_length]
            logger.warning(f"Text truncated to {max_length} characters")
        cleaned = bleach.clean(text, tags=[], strip=True)
        cleaned = ''.join(ch for ch in cleaned if ord(ch) >= 32 or ch in '\t\n\r')
        return cleaned.strip()

    @staticmethod
    def validate_user_id(user_id: Any) -> int:
        # Validate 64-bit positive Telegram user ID.
        try:
            uid = int(user_id)
            if uid <= 0 or uid >= 2**63: raise SecurityException("Invalid user ID")
            return uid
        except (ValueError, TypeError):
            raise SecurityException("Invalid user ID format")


rate_limiter = RateLimiter()
