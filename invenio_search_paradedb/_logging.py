"""Logging that uses structlog when it is installed.

InvenioRDM v14 does not ship structlog, so it is an optional dependency
(``invenio-search-paradedb[structlog]``). Without it, events go to the
standard library logger ``invenio_search_paradedb`` as
``event key=value …`` messages. Both loggers are called the same way::

    log = get_logger()
    log.info("index created", index=name)
"""

import logging
from typing import Any

SERVICE = "invenio-search-paradedb"


class StdlibLogger:
    """A minimal structlog-style wrapper around a standard library logger."""

    def __init__(self, logger: logging.Logger, context: dict[str, Any] | None = None):
        """Wrap ``logger`` with bound ``context``."""
        self._logger = logger
        self._context = context or {}

    def bind(self, **context: Any) -> "StdlibLogger":
        """Return a logger with additional context."""
        return StdlibLogger(self._logger, {**self._context, **context})

    def _log(self, level: int, event: str, **fields: Any) -> None:
        if not self._logger.isEnabledFor(level):
            return
        items = {**self._context, **fields}
        items.pop("service", None)  # the logger name already says it
        details = " ".join(f"{k}={v!r}" for k, v in items.items())
        self._logger.log(level, f"{event} {details}" if details else event)

    def debug(self, event: str, **fields: Any) -> None:
        """Log at DEBUG level."""
        self._log(logging.DEBUG, event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        """Log at INFO level."""
        self._log(logging.INFO, event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        """Log at WARNING level."""
        self._log(logging.WARNING, event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        """Log at ERROR level."""
        self._log(logging.ERROR, event, **fields)


def get_logger() -> Any:
    """A logger bound to this service: structlog if available."""
    try:
        import structlog
    except ImportError:
        return StdlibLogger(logging.getLogger("invenio_search_paradedb")).bind(
            service=SERVICE
        )
    return structlog.get_logger().bind(service=SERVICE)
