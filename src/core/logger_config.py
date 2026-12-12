# Configures logging for the application with sensitive data redaction.

import logging
import os
import re
import sys


def redact_sensitive_data(message: str) -> str:
    # Redact sensitive information like tokens, DB credentials, and personal data from log messages.
    if not isinstance(message, str): message = str(message)
    message = re.sub(r'(postgres(?:ql)?://[^:\s]+:)[^@\s]+(@)', r'\1***\2', message, flags=re.IGNORECASE)
    message = re.sub(r'[?&]key=[^& ]+', '?key=***', message)
    message = re.sub(r'bot\d+:[A-Za-z0-9_-]{35}', 'bot***:***', message, flags=re.IGNORECASE)
    message = re.sub(r'\+?\d{10,15}', '***', message)
    message = re.sub(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', '***@***.***', message)
    message = re.sub(r'(/[^/\s]+){3,}', '/***/', message)
    return message


class SecurityFilter(logging.Filter):
    # Filter to redact sensitive information from log records.

    def filter(self, record: logging.LogRecord) -> bool:
        if hasattr(record, 'msg'): record.msg = redact_sensitive_data(str(record.msg))
        if hasattr(record, 'args') and record.args:
            try:
                record.args = tuple(redact_sensitive_data(str(arg)) for arg in record.args)
            except (TypeError, AttributeError):
                pass
        return True


class SecurityEventLogger:
    # Logger for security-related events.

    def __init__(self, base_logger: logging.Logger):
        self.logger = base_logger

    def log_rate_limit(self, user_id: int, endpoint: str) -> None:
        # Log rate limiting events.
        self.logger.warning(f"RATE_LIMIT: User {user_id} exceeded limits for {endpoint}")

    def log_validation_error(self, user_id: int, error_type: str, details: str) -> None:
        # Log validation errors.
        self.logger.warning(f"VALIDATION_ERROR: User {user_id} - {error_type}: {redact_sensitive_data(details)}")


def setup_logging() -> logging.Logger:
    # Configure stdout logging with SecurityFilter redaction.
    log_level_str = os.getenv('LOG_LEVEL', 'INFO').upper()
    log_level = getattr(logging, log_level_str, logging.INFO)
    app_logger = logging.getLogger('foreign_cards_bot')
    app_logger.setLevel(log_level)
    if not app_logger.handlers:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(log_level)
        console_handler.addFilter(SecurityFilter())
        console_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
        app_logger.addHandler(console_handler)
    app_logger.propagate = False
    return app_logger


logger = setup_logging()
security_logger = SecurityEventLogger(logger)
