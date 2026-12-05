"""Configuration for invenio-search-paradedb.

All values can be overridden through the environment using Invenio's
``INVENIO_`` prefix, e.g. ``INVENIO_SEARCH_PARADEDB_DATABASE_URI``.
"""

SEARCH_PARADEDB_DATABASE_URI: str | None = None
"""SQLAlchemy URI of the ParadeDB database.

``None`` (default) reuses ``SQLALCHEMY_DATABASE_URI``, i.e. search documents
live in the same PostgreSQL database as the records. Set this to point search
at a separate ParadeDB instance (e.g. a read replica).
"""

SEARCH_PARADEDB_SCHEMA: str = "search"
"""PostgreSQL schema holding the per-index document tables and alias registry."""

SEARCH_PARADEDB_MIN_EXTENSION_VERSION: str = "0.25.0"
"""Minimum supported ``pg_search`` extension version."""

SEARCH_PARADEDB_STRICT_QUERIES: bool = True
"""Raise on query DSL constructs the translator does not support.

If ``False``, unsupported clauses are logged at WARNING level and dropped,
which may broaden results. Keep ``True`` outside of experimentation.
"""

SEARCH_PARADEDB_UPDATE_EXTENSION: bool = False
"""Update ``pg_search`` in the database when the application starts.

A database keeps the extension version it was created with, so after the
server is upgraded (e.g. a new ParadeDB image or ParadeDB Cloud release) the
database runs an older extension than the server's library until someone runs
``ALTER EXTENSION pg_search UPDATE``. If ``True``, each process does this at
startup when the versions differ. The database user must own the extension or
be a superuser; failures are logged as warnings and don't stop the app.
"""
