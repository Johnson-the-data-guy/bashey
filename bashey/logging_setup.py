"""Structured JSON logs to stdout. Never log tokens, cookies, auth headers or secrets."""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Extra fields we allow through to the JSON line. Anything else passed in `extra` is dropped,
# so a careless log call can't leak a header dict or token.
_ALLOWED_EXTRAS = (
    "path",
    "method",
    "status",
    "duration_ms",
    "client_ip",
    "event",
    "reference",
    "transfer_id",
    "funding_id",
    "release",
    "job",
    "error",
    "kind",
    "to",
    "subject",
    "bytes",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        for key in _ALLOWED_EXTRAS:
            if key in record.__dict__:
                line[key] = record.__dict__[key]
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Server loggers: send through our JSON handler. uvicorn's access log is replaced by our own
    # request log (it would print query strings, which can hold OAuth codes).
    for name in ("uvicorn", "uvicorn.error", "gunicorn.error", "rq.worker"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
