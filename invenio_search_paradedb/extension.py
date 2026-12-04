"""Checks for the ``pg_search`` PostgreSQL extension."""

import re

import structlog
from sqlalchemy import text
from sqlalchemy.engine import Connection

from .exceptions import ExtensionNotInstalledError

log = structlog.get_logger().bind(service="invenio-search-paradedb")


def _parse_version(version: str) -> tuple[int, ...]:
    """Parse ``"0.25.2"`` into ``(0, 25, 2)``, ignoring non-numeric suffixes."""
    parts = []
    for part in version.split("."):
        match = re.match(r"\d+", part)
        if not match:
            break
        parts.append(int(match.group()))
        if match.end() != len(part):
            break  # pre-release suffix such as "0-rc1"
    return tuple(parts)


def installed_version(conn: Connection) -> str | None:
    """Return the installed ``pg_search`` version, or ``None`` if missing."""
    return conn.execute(
        text("SELECT extversion FROM pg_extension WHERE extname = 'pg_search'")
    ).scalar_one_or_none()


def ensure_extension(conn: Connection, min_version: str, create: bool = False) -> str:
    """Verify ``pg_search`` is installed and recent enough.

    :param conn: An open SQLAlchemy connection.
    :param min_version: Minimum acceptable version, e.g. ``"0.25.0"``.
    :param create: Run ``CREATE EXTENSION IF NOT EXISTS pg_search`` first.
        Requires sufficient privileges.
    :returns: The installed version string.
    :raises ExtensionNotInstalledError: if missing or too old.
    """
    if create:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))

    version = installed_version(conn)
    if version is None:
        raise ExtensionNotInstalledError(
            "pg_search extension is not installed; use a ParadeDB image or run "
            "'CREATE EXTENSION pg_search'"
        )
    if _parse_version(version) < _parse_version(min_version):
        raise ExtensionNotInstalledError(
            f"pg_search {version} is older than the required {min_version}"
        )
    log.info("pg_search extension available", version=version)
    return version
