"""Structured JSON logging.

Logs are machine-readable because the questions asked of them are machine-shaped: *show me
every step of investigation X*, *which agents timed out in the last hour*, *what was the
context version when that patch was rejected*. Grepping prose for an identifier works until
the prose changes.

**Every record carries the trace id.** That is the single field that makes logs and traces one
system rather than two: a slow investigation found in Grafana is opened in Jaeger by its trace
id, and a suspicious span is explained by the log lines sharing it. Without it the two are
joined by timestamp and hope.

The investigation id, context version and agent are attached through a context variable rather
than passed to every call. A log line emitted three frames deep inside a tool should carry the
investigation it belongs to, and threading that through every signature would be noise that
goes stale the first time someone adds a helper.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from pythonjsonlogger.json import JsonFormatter

from nettrace.telemetry.tracing import current_trace_id

#: Fields attached to every record emitted inside an investigation.
_context: ContextVar[dict[str, Any]] = ContextVar("nettrace_log_context", default={})

#: Keys the formatter always emits, so a consumer can rely on their presence.
_BASE_FIELDS: Final = "%(asctime)s %(levelname)s %(name)s %(message)s"


class InvestigationFilter(logging.Filter):
    """Attaches investigation context and the active trace id to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in _context.get().items():
            setattr(record, key, value)

        trace_id = current_trace_id()
        if trace_id is not None:
            record.trace_id = trace_id
        return True


def configure_logging(*, level: str = "INFO", json_output: bool = True) -> None:
    """Install the log handler.

    Args:
        level: Threshold for the root logger.
        json_output: JSON when true, human-readable otherwise. Plain text is the better
            choice at a terminal during development - JSON is for whatever ships it onwards -
            and a developer who cannot read their own logs writes fewer of them.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(InvestigationFilter())

    if json_output:
        handler.setFormatter(
            JsonFormatter(
                _BASE_FIELDS,
                rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
                timestamp=False,
            )
        )
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)-28s %(message)s")
        )

    root = logging.getLogger()
    # Replace rather than append: basicConfig may already have run, and two handlers means
    # every line twice.
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    # These are chatty at INFO and say nothing NetTrace's own logs do not.
    for noisy in ("httpx", "httpcore", "asyncio", "sqlalchemy.engine.Engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    """Attach *fields* to every log record emitted inside the block.

    Nested blocks merge rather than replace, so an agent step inside an investigation carries
    both identifiers. Restored on exit, including when the block raises - otherwise a failed
    step would leak its agent name onto everything logged afterwards.
    """
    current = _context.get()
    token = _context.set({**current, **fields})
    try:
        yield
    finally:
        _context.reset(token)


def investigation_context(
    investigation_id: str,
    *,
    context_version: int | None = None,
    agent: str | None = None,
) -> Any:
    """Log context for one investigation, omitting whatever is not yet known."""
    fields: dict[str, Any] = {"investigation_id": investigation_id}
    if context_version is not None:
        fields["context_version"] = context_version
    if agent is not None:
        fields["agent"] = agent
    return log_context(**fields)


def event(logger: logging.Logger, event_type: str, message: str, **fields: Any) -> None:
    """Log a structured event.

    The event type is what makes a log stream queryable - ``event_type="patch_rejected"``
    is a filter, whereas the same information in prose is a regex that breaks when somebody
    rewords the message.
    """
    logger.info(message, extra={"event_type": event_type, **fields})
