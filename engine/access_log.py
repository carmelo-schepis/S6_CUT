from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import unquote

_SIGNED_QUERY_PARAMS = frozenset({"expires", "signature"})
_QUERY_PARAM_RE = re.compile(r"([?&])([^?=&\s\"'<>]+)=([^&\s\"'<>]+)")
_UVICORN_LOGGERS = ("uvicorn.access", "uvicorn.error")


def redact_signed_url_query(value: str) -> str:
    """Strip HMAC media tokens from text destined for production log sinks."""
    if "=" not in value:
        return value

    def _replace(match: re.Match[str]) -> str:
        sep, key, _ = match.groups()
        if unquote(key).lower() in _SIGNED_QUERY_PARAMS:
            return f"{sep}{key}=[redacted]"
        return match.group(0)

    return _QUERY_PARAM_RE.sub(_replace, value)


def _redact_log_args(args: Any) -> Any:
    """Redact signed query params from structured uvicorn log arguments."""
    if isinstance(args, tuple):
        changed = False
        items: list[Any] = []
        for item in args:
            if isinstance(item, str) and "=" in item:
                redacted = redact_signed_url_query(item)
                if redacted != item:
                    changed = True
                items.append(redacted)
            else:
                items.append(item)
        return tuple(items) if changed else args
    if isinstance(args, dict):
        changed = False
        updated: dict[Any, Any] = {}
        for key, item in args.items():
            if isinstance(item, str) and "=" in item:
                redacted = redact_signed_url_query(item)
                if redacted != item:
                    changed = True
                updated[key] = redacted
            else:
                updated[key] = item
        return updated if changed else args
    return args


class RedactSignedMediaAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = _redact_log_args(record.args)
        elif isinstance(record.msg, str):
            record.msg = redact_signed_url_query(record.msg)
        return True


def install_uvicorn_access_log_redaction() -> None:
    for logger_name in _UVICORN_LOGGERS:
        target = logging.getLogger(logger_name)
        if not any(isinstance(existing, RedactSignedMediaAccessLogFilter) for existing in target.filters):
            target.addFilter(RedactSignedMediaAccessLogFilter())
