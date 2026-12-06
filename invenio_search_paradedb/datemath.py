"""OpenSearch date math: ``now-1d/d``, ``2020-01-01||+1M``.

Rounding follows OpenSearch's range-query rules: ``gte`` and ``lt`` round
down to the start of the unit, ``gt`` and ``lte`` round up to its last
millisecond. Rounding and zone-less dates use ``time_zone`` (default UTC).
"""

import calendar
import re
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .exceptions import MapperParsingError
from .mapping import normalize_date, strftime

_STEP = re.compile(r"([+-])(\d*)([yMwdhHms])|/([yMwdhHms])")
_OFFSET = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


def parse_time_zone(value: str | None) -> tzinfo:
    """Parse ``Europe/Berlin``, ``+01:00`` or ``Z``.

    :raises MapperParsingError: for an unknown zone.
    """
    if not value or value in ("Z", "UTC"):
        return UTC
    if m := _OFFSET.match(value):
        sign = -1 if m[1] == "-" else 1
        delta = timedelta(hours=int(m[2]), minutes=int(m[3]))
        return timezone(sign * delta)
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise MapperParsingError(f"unknown time zone [{value}]") from exc


def _add_months(moment: datetime, months: int) -> datetime:
    month0 = moment.month - 1 + months
    year = moment.year + month0 // 12
    month = month0 % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def _apply(moment: datetime, sign: str, amount: int, unit: str) -> datetime:
    n = amount if sign == "+" else -amount
    match unit:
        case "y":
            return _add_months(moment, 12 * n)
        case "M":
            return _add_months(moment, n)
        case "w":
            return moment + timedelta(weeks=n)
        case "d":
            return moment + timedelta(days=n)
        case "h" | "H":
            return moment + timedelta(hours=n)
        case "m":
            return moment + timedelta(minutes=n)
        case _:
            return moment + timedelta(seconds=n)


def _round_down(moment: datetime, unit: str) -> datetime:
    match unit:
        case "y":
            return moment.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
        case "M":
            return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        case "w":
            start = moment - timedelta(days=moment.weekday())
            return start.replace(hour=0, minute=0, second=0, microsecond=0)
        case "d":
            return moment.replace(hour=0, minute=0, second=0, microsecond=0)
        case "h" | "H":
            return moment.replace(minute=0, second=0, microsecond=0)
        case "m":
            return moment.replace(second=0, microsecond=0)
        case _:
            return moment.replace(microsecond=0)


def _round_up(moment: datetime, unit: str) -> datetime:
    start = _round_down(moment, unit)
    following = _apply(start, "+", 1, unit)
    return following - timedelta(milliseconds=1)


def resolve(
    value: Any,
    now: datetime,
    round_up: bool = False,
    time_zone: str | None = None,
    date_format: str | None = None,
) -> datetime:
    """Resolve a date or date-math expression to an aware UTC datetime.

    :param value: A date (string or epoch number) or date-math expression.
    :param now: The current time, used for ``now``.
    :param round_up: Round ``/unit`` up (``gt``, ``lte``) instead of down.
    :raises MapperParsingError: if the value cannot be parsed.
    """
    zone = parse_time_zone(time_zone)
    if not isinstance(value, str):
        return datetime.fromisoformat(
            normalize_date(value, date_format).replace("Z", "+00:00")
        )
    text = value.strip()
    if text.startswith("now"):
        anchor, math = now.astimezone(zone), text[3:]
    else:
        raw, _, math = text.partition("||")
        anchor = datetime.fromisoformat(
            normalize_date(raw, date_format).replace("Z", "+00:00")
        )
        if not _has_offset(raw) and not raw.strip().lstrip("-").isdigit():
            # zone-less dates are local times in time_zone
            anchor = anchor.replace(tzinfo=zone)
        anchor = anchor.astimezone(zone)
        if round_up and (unit := _precision(raw)):
            # missing components round up too: "lte": "2025" is the end of 2025
            anchor = _round_up(anchor, unit)
    pos = 0
    moment = anchor
    while pos < len(math):
        m = _STEP.match(math, pos)
        if not m:
            raise MapperParsingError(f"failed to parse date math [{value}]")
        if m[4]:
            moment = (_round_up if round_up else _round_down)(moment, m[4])
        else:
            moment = _apply(moment, m[1], int(m[2] or 1), m[3])
        pos = m.end()
    return moment.astimezone(UTC)


_PRECISION = [
    (re.compile(r"^\d{4}$"), "y"),
    (re.compile(r"^\d{4}-\d{2}$"), "M"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "d"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}$"), "h"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}$"), "m"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}$"), "s"),
]


def _precision(raw: str) -> str | None:
    """The smallest unit a zone-less date string specifies."""
    text = raw.strip()
    return next((unit for pattern, unit in _PRECISION if pattern.match(text)), None)


def _has_offset(raw: str) -> bool:
    return bool(re.search(r"(Z|[+-]\d{2}:?\d{2})$", raw.strip())) and "T" in raw


def to_rfc3339(moment: datetime) -> str:
    """Format like projected dates (UTC, microseconds only when set)."""
    moment = moment.astimezone(UTC)
    if moment.microsecond:
        return strftime(moment, "%Y-%m-%dT%H:%M:%S.%fZ")
    return strftime(moment, "%Y-%m-%dT%H:%M:%SZ")
