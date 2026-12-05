"""Checks for the ``pg_search`` PostgreSQL extension."""

import re

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ._logging import get_logger
from .exceptions import ExtensionNotInstalledError

log = get_logger()


def parse_version(version: str) -> tuple[int, ...]:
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
    if parse_version(version) < parse_version(min_version):
        raise ExtensionNotInstalledError(
            f"pg_search {version} is older than the required {min_version}"
        )
    log.info("pg_search extension available", version=version)
    return version


# Serialises updates when several processes (web, Celery) start at once.
_UPDATE_LOCK = (
    "SELECT pg_advisory_xact_lock(hashtext('invenio_search_paradedb.update'))"
)


def available_version(conn: Connection) -> str | None:
    """Return the ``pg_search`` version the server's library provides."""
    return conn.execute(
        text(
            "SELECT default_version FROM pg_available_extensions "
            "WHERE name = 'pg_search'"
        )
    ).scalar_one_or_none()


def update_extension(conn: Connection, lock_timeout: str = "10s") -> str | None:
    """Update ``pg_search`` in the database to the server's library version.

    A database keeps the extension version it was created with; upgrading
    the server image replaces the library but not the extension's SQL
    objects. This runs ``ALTER EXTENSION pg_search UPDATE`` when they differ.
    Requires the privileges to alter the extension (its owner or superuser).

    :param conn: An open SQLAlchemy connection inside a transaction.
    :param lock_timeout: Give up rather than wait behind long-running queries.
    :returns: The version updated from, or ``None`` if nothing was done.
    """
    conn.execute(text(_UPDATE_LOCK))
    installed = installed_version(conn)
    available = available_version(conn)
    if installed is None or available is None:
        return None
    if parse_version(installed) >= parse_version(available):
        return None
    conn.execute(
        text("SELECT set_config('lock_timeout', :t, true)"), {"t": lock_timeout}
    )
    conn.execute(text("ALTER EXTENSION pg_search UPDATE"))
    log.info("pg_search extension updated", previous=installed, version=available)
    return installed
