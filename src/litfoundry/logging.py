"""Structured JSON logging for LitFoundry."""

import json
import logging
import re
from itertools import count
from logging import Formatter, LogRecord
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from litfoundry.process_lock import ProcessLock


class RedactionFilter(logging.Filter):
    """Filter that redacts sensitive information from log records."""

    # Patterns for common secret types
    REDACTION_PATTERNS = [
        # Passwords, secrets, tokens, keys
        (r'"password"\s*:\s*"[^"]*"', '"password": "***"'),
        (r'"secret"\s*:\s*"[^"]*"', '"secret": "***"'),
        (r'"token"\s*:\s*"[^"]*"', '"token": "***"'),
        (r'"api_key"\s*:\s*"[^"]*"', '"api_key": "***"'),
        (r'"apikey"\s*:\s*"[^"]*"', '"apikey": "***"'),
        (r'"refresh_token"\s*:\s*"[^"]*"', '"refresh_token": "***"'),
        (r'"access_token"\s*:\s*"[^"]*"', '"access_token": "***"'),
        (r'"csrf_token"\s*:\s*"[^"]*"', '"csrf_token": "***"'),
        (r'"session_token"\s*:\s*"[^"]*"', '"session_token": "***"'),
        (r'"bootstrap_token"\s*:\s*"[^"]*"', '"bootstrap_token": "***"'),
        (r'"service_account_password"\s*:\s*"[^"]*"', '"service_account_password": "***"'),
        (r'"ldap_password"\s*:\s*"[^"]*"', '"ldap_password": "***"'),
        # OAuth/OIDC
        (r'"client_secret"\s*:\s*"[^"]*"', '"client_secret": "***"'),
        (r'"authorization"\s*:\s*"Bearer\s+[^\s"]*"', '"authorization": "Bearer ***"'),
        (r'"authorization"\s*:\s*"Basic\s+[^\s"]*"', '"authorization": "Basic ***"'),
        # Common field names with values
        (r"password\s*=\s*[^\s,;}\]]*", "password=***"),
        (r"token\s*=\s*[^\s,;}\]]*", "token=***"),
        (r"key\s*=\s*[^\s,;}\]]*", "key=***"),
        (r"secret\s*=\s*[^\s,;}\]]*", "secret=***"),
        # Catch quoted passwords in exception messages (e.g., 'password is "SECRET"')
        (r'(?i)password\s+is\s+"([^"]*)"', r'password is "***"'),
    ]

    @classmethod
    def redact(cls, value: str) -> str:
        """Replace secrets in a piece of text."""
        for pattern, replacement in cls.REDACTION_PATTERNS:
            value = re.sub(pattern, replacement, value, flags=re.IGNORECASE)
        return value

    def filter(self, record: LogRecord) -> bool:
        """Redact sensitive information from the log record.

        Applies redaction to:
        - Message and formatted arguments
        - Exception text and tracebacks
        """
        # Redact message
        record.msg = self.redact(record.getMessage())
        record.args = ()

        # Redact exception text if present
        # exc_text is the formatted exception string (including traceback)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)

        return True


redact = RedactionFilter.redact


class JSONFormatter(Formatter):
    """JSON formatter for structured logging."""

    def __init__(self, process_name: str = "litfoundry"):
        """Initialize the JSON formatter.

        Args:
            process_name: Name of the process (e.g., 'litfoundry-server', 'litfoundry-worker')

        """
        super().__init__()
        self.process_name = process_name

    def format(self, record: LogRecord) -> str:
        """Format a log record as JSON.

        Ensures UTC timestamps and includes required event field.
        """
        # Format timestamp in UTC (Z suffix indicates UTC)
        import time

        ct = time.gmtime(record.created)  # Use gmtime for UTC, not localtime
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", ct)
        # Add milliseconds manually
        milliseconds = int((record.created % 1) * 1000)
        timestamp = f"{timestamp}.{milliseconds:03d}Z"

        log_obj: dict[str, Any] = {
            "timestamp": timestamp,
            "level": record.levelname,
            "event": record.name,  # Required field for structured logging
            "process": self.process_name,
            "logger": record.name,
            "message": record.getMessage(),
        }

        # Add optional fields if present
        if hasattr(record, "request_id") and record.request_id:
            log_obj["request_id"] = record.request_id

        if hasattr(record, "job_id") and record.job_id:
            log_obj["job_id"] = record.job_id

        if hasattr(record, "project_id") and record.project_id:
            log_obj["project_id"] = record.project_id

        if hasattr(record, "user_id") and record.user_id:
            log_obj["user_id"] = record.user_id

        # Add exception info if present
        if record.exc_info:
            # Formatted only here, after filters ran, so redact it here too.
            log_obj["exception"] = redact(self.formatException(record.exc_info))
        if record.stack_info:
            log_obj["stack"] = redact(self.formatStack(record.stack_info))

        return json.dumps(log_obj)


class LitFoundryFileHandler(RotatingFileHandler):
    """File handler owned by LitFoundry, not the embedding process."""


class WorkerLog:
    """A worker log file name reserved for one process."""

    def __init__(self, file_name: str, lock: ProcessLock):
        """Keep the lock that reserves the name."""
        self.file_name = file_name
        self._lock = lock

    def release(self) -> None:
        """Let another worker use this name."""
        self._lock.release(unlink=False)


def claim_worker_log(data_root: Path) -> WorkerLog:
    """Reserve the first unused worker log name.

    Names are numbered and reused rather than unique, so the total size of the
    logs stays bounded.
    """
    logs_dir = data_root / "logs"
    logs_dir.mkdir(exist_ok=True)
    for number in count(1):
        name = f"litfoundry-worker-{number}"
        lock = ProcessLock(logs_dir / f".{name}.lock")
        if lock.acquire():
            return WorkerLog(f"{name}.log", lock)
    raise AssertionError("unreachable")


def shutdown_logging() -> None:
    """Release only LitFoundry-owned log files."""
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        if isinstance(handler, LitFoundryFileHandler):
            root_logger.removeHandler(handler)
            handler.close()


def setup_logging(
    data_root: Path,
    process_name: str = "litfoundry",
    level: int = logging.INFO,
    max_bytes: int = 10 * 1024 * 1024,  # 10 MB
    backup_count: int = 10,  # 10 files
    file_name: str = "litfoundry.log",
) -> None:
    """Set up structured JSON logging for LitFoundry.

    Args:
        data_root: Path to the data root directory
        process_name: Name of the process (server, worker, etc.)
        level: Logging level (default: INFO)
        max_bytes: Maximum size of a log file before rotation
        backup_count: Number of backup files to keep
        file_name: Log file inside logs/. Each process needs its own, because
            processes cannot share a rotating file.

    """
    logs_dir = data_root / "logs"
    logs_dir.mkdir(exist_ok=True)

    # Create the root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Remove existing handlers to avoid duplicates
    shutdown_logging()

    # Create rotating file handler
    log_file = logs_dir / file_name
    file_handler = LitFoundryFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)

    # Create formatter and filter
    formatter = JSONFormatter(process_name=process_name)
    redaction_filter = RedactionFilter()

    # Attach formatter and filter
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redaction_filter)

    # Add handler to root logger
    root_logger.addHandler(file_handler)


def get_structured_logger(name: str) -> logging.LoggerAdapter:
    """Get a structured logger with context support.

    Returns a LoggerAdapter that supports adding structured fields
    like request_id, job_id, etc.

    Args:
        name: Logger name (typically __name__)

    Returns:
        A LoggerAdapter for structured logging

    """
    base_logger = logging.getLogger(name)
    return logging.LoggerAdapter(base_logger, {})
