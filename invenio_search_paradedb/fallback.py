"""What happens when a search part runs in SQL instead of inside ParadeDB.

Queries and aggregations pg_search can't express are evaluated in SQL: a
condition checked on the rows ParadeDB returns, or aggregations computed
from the matched documents. That keeps searches working, but it can be slow
over many documents, and an aggregation ParadeDB *refuses* usually points to
a bug. :class:`FallbackPolicy` decides, per client:

* ``mode`` (``SEARCH_PARADEDB_FALLBACK``): ``"allow"`` logs fallbacks at
  DEBUG; ``"warn"`` (default) logs unexpected ones (ParadeDB refused, or its
  result was incomplete) at WARNING, once per process and cause; ``"error"``
  raises on every fallback, to find them in tests and development.
* ``allow_expensive_queries`` (``SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES``):
  ``False`` rejects queries that run in SQL, like OpenSearch's
  ``search.allow_expensive_queries``.
* ``max_rows`` (``SEARCH_PARADEDB_FALLBACK_MAX_ROWS``) and ``timeout``
  (``SEARCH_PARADEDB_FALLBACK_TIMEOUT``) bound aggregations computed in SQL:
  over more matched documents, or when they run longer, the aggregations are
  returned empty (with a warning) instead of loading the database server.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from ._logging import get_logger
from .exceptions import UnsupportedQueryError

log = get_logger()

MODES = ("allow", "warn", "error")


class FallbackError(UnsupportedQueryError):
    """A search part would run in SQL and the policy forbids it (HTTP 400)."""


@dataclass
class FallbackPolicy:
    """How SQL fallbacks are reported and bounded."""

    mode: str = "warn"
    allow_expensive_queries: bool = True
    max_rows: int | None = 100_000
    timeout: int | str | None = "10s"
    _warned: set[tuple[Any, ...]] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        """Validate the mode and the timeout."""
        if self.mode not in MODES:
            raise ValueError(
                f"SEARCH_PARADEDB_FALLBACK must be one of {', '.join(MODES)}, "
                f"not {self.mode!r}"
            )
        self.timeout_ms = _milliseconds(self.timeout)

    @classmethod
    def from_config(cls, config: Any) -> "FallbackPolicy":
        """The policy from a Flask config (or any mapping)."""
        defaults = cls()
        return cls(
            mode=config.get("SEARCH_PARADEDB_FALLBACK", defaults.mode),
            allow_expensive_queries=config.get(
                "SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES",
                defaults.allow_expensive_queries,
            ),
            max_rows=config.get("SEARCH_PARADEDB_FALLBACK_MAX_ROWS", defaults.max_rows),
            timeout=config.get("SEARCH_PARADEDB_FALLBACK_TIMEOUT", defaults.timeout),
        )

    # -- queries -------------------------------------------------------------

    def query(self, causes: list[str], index: str) -> None:
        """Query clauses (``causes``, e.g. ``"wildcard [title]"``) run in SQL."""
        if not causes:
            return
        if not self.allow_expensive_queries:
            raise FallbackError(
                f"[{causes[0].split(' ', 1)[0]}] queries cannot be executed when "
                f"'SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES' is set to false"
            )
        if self.mode == "error":
            raise FallbackError(
                f"query runs in SQL, not in ParadeDB: {', '.join(causes)}"
            )
        log.debug("query runs in SQL", index=index, causes=causes)

    # -- aggregations ----------------------------------------------------------

    def aggregations(
        self, names: list[str], cause: str, index: str, expected: bool = True
    ) -> None:
        """Aggregations ``names`` are computed in SQL because of ``cause``.

        :param expected: The package chose SQL (an unsupported aggregation or
            query); ``False`` if ParadeDB refused or gave an incomplete result.
        """
        if not names:
            return
        if self.mode == "error":
            raise FallbackError(
                f"aggregations [{', '.join(names)}] run in SQL, not in ParadeDB: "
                f"{cause}"
            )
        fields = {"index": index, "aggregations": names, "cause": cause}
        if expected or self.mode == "allow":
            log.debug("aggregations run in SQL", **fields)
        else:
            self.warn_once("aggregations run in SQL", (index, cause), **fields)

    def limited(self, names: list[str], cause: str, index: str) -> None:
        """Aggregations ``names`` are returned empty because of a limit."""
        if self.mode == "error":
            raise FallbackError(f"aggregations [{', '.join(names)}] {cause}")
        self.warn_once(
            "aggregations returned empty",
            (index, cause.split(" (", 1)[0]),
            index=index,
            aggregations=names,
            cause=cause,
        )

    def warn_once(self, event: str, key: tuple[Any, ...], **fields: Any) -> None:
        """Log at WARNING the first time for ``key``, at DEBUG after."""
        if key in self._warned:
            log.debug(event, **fields)
            return
        self._warned.add(key)
        log.warning(event, **fields)


_UNITS = {"ms": 1, "s": 1000, "min": 60_000, "h": 3_600_000}


def _milliseconds(value: int | str | None) -> int:
    """A duration in milliseconds; 0 means no limit.

    PostgreSQL style: ``"10s"``, ``"500ms"``, ``"2min"``; a number is
    milliseconds.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, int):
        return max(value, 0)
    match = re.fullmatch(r"\s*(\d+)\s*(ms|s|min|h)?\s*", str(value))
    if match is None:
        raise ValueError(
            f"SEARCH_PARADEDB_FALLBACK_TIMEOUT must be a duration like '10s', "
            f"not {value!r}"
        )
    return int(match.group(1)) * _UNITS[match.group(2) or "ms"]
