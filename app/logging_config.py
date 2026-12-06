"""Central logging configuration shared by the web app and the worker."""
from __future__ import annotations

import json
import logging
import os

_CONFIGURED = "_sz_configured"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            if record.exc_info[1] is not None:
                payload["error"] = safe_error_text(record.exc_info[1])
            payload["traceback"] = scrub_traceback(record.exc_info[2])
        return json.dumps(payload, default=str)


def scrub_traceback(tb) -> str:
    """Stack frames only: exception messages (psycopg DETAIL lines) can carry row values and e-mail addresses."""
    import traceback

    return "".join(traceback.format_tb(tb, limit=12)) if tb is not None else ""


def safe_error_text(exc: BaseException) -> str:
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if primary:
        return f"{type(exc).__name__}: {primary}"
    return f"{type(exc).__name__}: {exc}"


def configure_logging(level: str | None = None) -> logging.Logger:
    """Attach one JSON handler to the `storyzenic` logger tree (idempotent); level from LOG_LEVEL."""
    root = logging.getLogger("storyzenic")
    if getattr(root, _CONFIGURED, False):
        return root
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel((level or os.environ.get("LOG_LEVEL", "INFO")).upper())
    setattr(root, _CONFIGURED, True)
    return root
