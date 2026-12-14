"""Rotating file sink for authentication records.

Lightfall's loguru output has no file sink by default, so login-time evidence
(which lifetime a service key was requested with, what the server granted) is
gone once the in-memory buffer evicts it. This keeps only ``lightfall.auth``
records, INFO and up, in ``~/lightfall/logs/auth.log``.

Auth code logs keys by ``first_eight`` only. As a backstop the sink redacts
anything shaped like a bearer/apikey credential or a JWT before writing.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from lightfall.utils.logging import logger

AUTH_LOG_NAME = "auth.log"
AUTH_LOG_ROTATION = "5 MB"
AUTH_LOG_RETENTION = "4 weeks"

_REDACTIONS = (
    (re.compile(r"(?i)\b(bearer|apikey)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), "<redacted-jwt>"),
)

_sink_id: int | None = None


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _is_auth_record(record: dict[str, Any]) -> bool:
    name = record.get("name") or ""
    if name != "lightfall.auth" and not name.startswith("lightfall.auth."):
        return False
    # Redacted copy in extra (not message): the record dict is shared with other sinks.
    record["extra"]["auth_message"] = redact(record["message"])
    return True


_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS ZZ} | {level: <8} | {name}:{function}:{line} - "
    "{extra[auth_message]}\n{exception}"
)


def default_auth_log_path() -> Path:
    return Path.home() / "lightfall" / "logs" / AUTH_LOG_NAME


def add_auth_log_sink(path: Path | None = None) -> int | None:
    """Add the auth file sink once. Set LIGHTFALL_AUTH_LOG=0 to disable.

    Returns the loguru sink id, or None when disabled or the file can't be opened.
    """
    global _sink_id
    if _sink_id is not None:
        return _sink_id
    if os.environ.get("LIGHTFALL_AUTH_LOG", "1") == "0":
        return None
    path = path or default_auth_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _sink_id = logger.add(
            path,
            level="INFO",
            filter=_is_auth_record,
            format=_FORMAT,
            rotation=AUTH_LOG_ROTATION,
            retention=AUTH_LOG_RETENTION,
            encoding="utf-8",
            enqueue=True,  # mints run on a login worker thread
        )
    except Exception as e:  # never let logging setup break startup
        logger.warning("auth log sink unavailable at {}: {}", path, e)
        return None
    return _sink_id


def remove_auth_log_sink() -> None:
    global _sink_id
    if _sink_id is not None:
        try:
            logger.remove(_sink_id)
        except ValueError:
            pass
        _sink_id = None
