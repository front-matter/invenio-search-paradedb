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

SEARCH_PARADEDB_MIN_EXTENSION_VERSION: str = "0.27.0"
"""Minimum supported ``pg_search`` extension version."""

SEARCH_PARADEDB_STRICT_QUERIES: bool = True
"""Raise on query DSL constructs the translator does not support.

If ``False``, unsupported clauses are logged at WARNING level and dropped,
which may broaden results. Keep ``True`` outside of experimentation.
"""

SEARCH_PARADEDB_SORT_FIELDS: list[str] | None = None
"""Fields that new indices sort from typed, indexed columns.

ParadeDB returns the top hits of a sorted search straight from its index only
for columns; other sorts read every matching document. Entries are field paths,
``-`` first for descending sorts (``["-created", "created"]``); each mapped
date, number or keyword field gets a column (at most 30 columns per index,
analyzers included). ``None`` (default) takes the fields of the application's
sort options, every ``*_SORT_OPTIONS`` setting (``RDM_SORT_OPTIONS``, …).

Stored per index as ``index.paradedb.sort_fields``; existing indices get the
columns with ``put_settings`` on that setting.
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
