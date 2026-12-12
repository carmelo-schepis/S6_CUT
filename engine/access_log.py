from __future__ import annotations

import logging
import re
from typing import Any

_SIGNED_QUERY_RE = re.compile(r"([?&](?:expires|signature)=)[^&\s\"'<>]+", re.IGNORECASE)


def redact_signed_url_query(value: str) -> str:
    """Strip HMAC media tokens from text destined for production log sinks."""
    return _SIGNED_QUERY_RE.sub(r"\1[redacted]", value)


def _redact_log_args(args: Any) -> Any:
    """Uvicorn access logs pass (client, method, full_path, version, status) as args."""
    if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
        redacted_path = redact_signed_url_query(args[2])
        if redacted_path != args[2]:
            return args[:2] + (redacted_path,) + args[3:]
    return args


class RedactSignedMediaAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = _redact_log_args(record.args)
        elif isinstance(record.msg, str):
            record.msg = redact_signed_url_query(record.msg)
        return True


def install_uvicorn_access_log_redaction() -> None:
    logging.getLogger("uvicorn.access").addFilter(RedactSignedMediaAccessLogFilter())