from datetime import UTC, datetime

import pytest

from invenio_search_paradedb.datemath import parse_time_zone, resolve, to_rfc3339
from invenio_search_paradedb.exceptions import MapperParsingError

NOW = datetime(2026, 12, 4, 15, 30, 45, tzinfo=UTC)


@pytest.mark.parametrize(
    ("expr", "round_up", "tz", "expected"),
    [
        ("now", False, None, "2026-12-04T15:30:45Z"),
        ("now-1d", False, None, "2026-12-03T15:30:45Z"),
        ("now-1d/d", False, None, "2026-12-03T00:00:00Z"),
        ("now-1d/d", True, None, "2026-12-03T23:59:59.999000Z"),
        ("now/M", False, None, "2026-12-01T00:00:00Z"),
        ("now/M", True, None, "2026-12-31T23:59:59.999000Z"),
        ("now/y", False, None, "2026-01-01T00:00:00Z"),
        ("now/w", False, None, "2026-11-30T00:00:00Z"),
        ("now+2h/h", False, None, "2026-12-04T17:00:00Z"),
        ("now-90m", False, None, "2026-12-04T14:00:45Z"),
        ("now-1y-1M", False, None, "2025-11-04T15:30:45Z"),
        ("2020-01-31||+1M", False, None, "2020-02-29T00:00:00Z"),
        ("2020-01-31||+1M/d", True, None, "2020-02-29T23:59:59.999000Z"),
        ("2020", False, None, "2020-01-01T00:00:00Z"),
        ("2020||/y", True, None, "2020-12-31T23:59:59.999000Z"),
        ("2020-05-06", False, "Europe/Berlin", "2020-05-05T22:00:00Z"),
        ("2020-05-06T10:00:00Z", False, "Europe/Berlin", "2020-05-06T10:00:00Z"),
        ("now/d", False, "+02:00", "2026-12-03T22:00:00Z"),
        ("now/d", False, "-05:00", "2026-12-04T05:00:00Z"),
        (1588748889000, False, None, "2020-05-06T07:08:09Z"),
        # missing components round up for gt/lte
        ("2020", True, None, "2020-12-31T23:59:59.999000Z"),
        ("2020-02", True, None, "2020-02-29T23:59:59.999000Z"),
        ("2020-02-03", True, None, "2020-02-03T23:59:59.999000Z"),
        ("2020-02-03T10:15:00", True, None, "2020-02-03T10:15:00.999000Z"),
        ("2020-02-03T10:15:00Z", True, None, "2020-02-03T10:15:00Z"),
    ],
)
def test_resolve(expr, round_up: bool, tz: str | None, expected: str) -> None:
    assert to_rfc3339(resolve(expr, NOW, round_up, tz)) == expected


@pytest.mark.parametrize("expr", ["now-1x", "now-", "yesterday", "2020-13-01"])
def test_resolve_errors(expr: str) -> None:
    with pytest.raises(MapperParsingError):
        resolve(expr, NOW)


def test_time_zone_errors() -> None:
    with pytest.raises(MapperParsingError):
        parse_time_zone("Mars/Olympus")
