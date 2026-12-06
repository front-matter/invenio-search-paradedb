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

SEARCH_PARADEDB_MIN_EXTENSION_VERSION: str = "0.27.1"
"""Minimum supported ``pg_search`` extension version."""

SEARCH_PARADEDB_STRICT_QUERIES: bool = True
"""Raise on query DSL constructs the translator does not support.

If ``False``, unsupported clauses are logged at WARNING level and dropped,
which may broaden results. Keep ``True`` outside of experimentation.
"""

SEARCH_PARADEDB_FALLBACK: str = "warn"
"""What happens when part of a search runs in SQL instead of inside ParadeDB.

``"allow"`` logs it at DEBUG; ``"warn"`` logs unexpected fallbacks (ParadeDB
refused an aggregation, or its result was incomplete) at WARNING, once per
process and cause; ``"error"`` rejects every search that needs SQL with a
400 error, to find fallbacks in tests and development.
"""

SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES: bool = True
"""``False`` rejects queries ParadeDB can't run itself (``wildcard``,
``regexp`` and some ``range``, ``term`` and ``exists`` queries on JSON
fields), like OpenSearch's ``search.allow_expensive_queries``."""

SEARCH_PARADEDB_FALLBACK_MAX_ROWS: int | None = 100_000
"""Aggregations computed in SQL over more matching documents are returned
empty, with a warning, instead of loading the database server. ``None``: no
limit."""

SEARCH_PARADEDB_FALLBACK_TIMEOUT: int | str | None = "10s"
"""Aggregations computed in SQL that run longer are returned empty, with a
warning (``statement_timeout`` for those statements; a lower session timeout
is kept). A duration like ``"10s"`` or milliseconds; ``None`` or 0: no limit.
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
