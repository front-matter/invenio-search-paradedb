"""Catalog of indices, aliases and templates stored in PostgreSQL.

Tables (in the configured schema, ``search`` by default):

* ``_indices``: one row per index, with the OpenSearch mappings and settings
  and the name of the table that holds its documents.
* ``_aliases``: alias memberships (``alias``, ``index_name``,
  ``is_write_index``, ``filter``).
* ``_templates``: legacy, composable (``index``) and component templates.

Names starting with ``_`` are not valid OpenSearch index names, so catalog
tables never collide with index tables.
"""

import fnmatch
import hashlib
import json
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ._logging import get_logger
from .ddl import (
    ALIASES_TABLE,
    CATALOG_LOCK_KEY,
    INDICES_TABLE,
    META_TABLE,
    TEMPLATES_TABLE,
    catalog_ddl,
    quote_ident,
)
from .exceptions import ExtensionNotInstalledError
from .extension import installed_version
from .mapping import IndexLayout, translate
from .responses import index_not_found

log = get_logger()


@dataclass(frozen=True)
class IndexRecord:
    """A row of the ``_indices`` catalog table."""

    name: str
    table_name: str
    uuid: str
    mappings: dict[str, Any]
    settings: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class AliasRecord:
    """A row of the ``_aliases`` catalog table."""

    alias: str
    index_name: str
    is_write_index: bool | None
    filter: dict[str, Any] | None

    def body(self) -> dict[str, Any]:
        """The alias as it appears in ``get_alias`` responses."""
        body: dict[str, Any] = {}
        if self.filter is not None:
            body["filter"] = self.filter
        if self.is_write_index is not None:
            body["is_write_index"] = self.is_write_index
        return body


def _fingerprint(mappings: dict[str, Any], settings: dict[str, Any]) -> str:
    raw = json.dumps([mappings, settings], sort_keys=True).encode()
    return hashlib.sha1(raw).hexdigest()


class Catalog:
    """Access to the catalog tables of one schema."""

    def __init__(self, engine: Engine, schema: str) -> None:
        """Bind to a database and schema."""
        self.engine = engine
        self.schema = schema
        self._ready = False
        self._lock = threading.Lock()
        # conn.info key of the state read in the connection's transaction
        self._txn_key = f"invenio_search_paradedb.catalog:{schema}"
        self._layouts: dict[str, tuple[str, IndexLayout]] = {}
        # (version, xmin) of the _meta row -> (indices, aliases)
        self._snapshot: (
            tuple[tuple[int, str], dict[str, IndexRecord], list[AliasRecord]] | None
        ) = None

    def table(self, name: str) -> str:
        """Quoted, schema-qualified name of a catalog or index table."""
        return f"{quote_ident(self.schema)}.{quote_ident(name)}"

    # -- bootstrap ---------------------------------------------------------

    def ensure(self) -> None:
        """Create the schema and catalog tables, once per process.

        Runs in its own transaction, serialised across processes with an
        advisory lock.
        """
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.engine.begin() as conn:
                if installed_version(conn) is None:
                    raise ExtensionNotInstalledError(
                        "pg_search extension is not installed; use a ParadeDB "
                        "image or run 'CREATE EXTENSION pg_search'"
                    )
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": CATALOG_LOCK_KEY},
                )
                for statement in catalog_ddl(self.schema):
                    conn.execute(text(statement))
            self._ready = True
            log.debug("catalog ready", schema=self.schema)

    def begin(self) -> Any:
        """Ensure the catalog exists and open a transaction."""
        self.ensure()
        return self.engine.begin()

    # -- indices -----------------------------------------------------------

    def _state(
        self, conn: Connection
    ) -> tuple[dict[str, IndexRecord], list[AliasRecord]]:
        """Indices and aliases, cached per catalog version.

        Every change to indices or aliases bumps ``_meta.version`` in the same
        transaction. The cache key also contains the row's ``xmin`` (the
        writing transaction), so a snapshot read inside a transaction that is
        rolled back can never be served to other transactions.
        """
        txn = conn.get_transaction()
        cached = conn.info.get(self._txn_key)
        if txn is not None and cached is not None and cached[0] is txn:
            return cached[1]
        # One round trip per transaction: the cache key, and pg_search's
        # planner warnings off for the searches that follow.
        row = conn.execute(
            text(
                "SELECT version, xmin::text, "
                "set_config('paradedb.planner_warnings', 'off', true) "
                f"FROM {self.table(META_TABLE)} WHERE id = 1"
            )
        ).one()
        key = (row[0], row[1])
        state = self._cached_state(conn, key)
        if txn is not None:
            conn.info[self._txn_key] = (txn, state)
        return state

    def _cached_state(
        self, conn: Connection, key: tuple[int, str]
    ) -> tuple[dict[str, IndexRecord], list[AliasRecord]]:
        snapshot = self._snapshot
        if snapshot is not None and snapshot[0] == key:
            return snapshot[1], snapshot[2]
        rows = conn.execute(
            text(
                "SELECT name, table_name, uuid::text, mappings, settings, created_at "
                f"FROM {self.table(INDICES_TABLE)} ORDER BY name"
            )
        )
        indices = {row.name: IndexRecord(*row) for row in rows}
        rows = conn.execute(
            text(
                "SELECT alias, index_name, is_write_index, filter "
                f"FROM {self.table(ALIASES_TABLE)} ORDER BY alias, index_name"
            )
        )
        aliases = [AliasRecord(*row) for row in rows]
        self._snapshot = (key, indices, aliases)  # type: ignore[assignment]
        return indices, aliases

    def _bump(self, conn: Connection) -> None:
        """Mark the catalog as changed."""
        conn.info.pop(self._txn_key, None)
        conn.execute(
            text(
                f"UPDATE {self.table(META_TABLE)} SET version = version + 1 "
                "WHERE id = 1"
            )
        )

    def indices(self, conn: Connection) -> dict[str, IndexRecord]:
        """All indices by name."""
        return dict(self._state(conn)[0])

    def get_index(
        self, conn: Connection, name: str, for_update: bool = False
    ) -> IndexRecord | None:
        """One index, optionally locking its catalog row."""
        lock = " FOR UPDATE" if for_update else ""
        row = conn.execute(
            text(
                "SELECT name, table_name, uuid::text, mappings, settings, created_at "
                f"FROM {self.table(INDICES_TABLE)} WHERE name = :name{lock}"
            ),
            {"name": name},
        ).one_or_none()
        return IndexRecord(*row) if row else None

    def insert_index(
        self,
        conn: Connection,
        name: str,
        table_name: str,
        mappings: dict[str, Any],
        settings: dict[str, Any],
    ) -> IndexRecord:
        """Register a new index."""
        row = conn.execute(
            text(
                f"INSERT INTO {self.table(INDICES_TABLE)} "
                "(name, table_name, uuid, mappings, settings) VALUES "
                "(:name, :table_name, :uuid, CAST(:mappings AS jsonb), "
                "CAST(:settings AS jsonb)) "
                "RETURNING name, table_name, uuid::text, mappings, settings, created_at"
            ),
            {
                "name": name,
                "table_name": table_name,
                "uuid": str(uuid.uuid4()),
                "mappings": json.dumps(mappings),
                "settings": json.dumps(settings),
            },
        ).one()
        self._bump(conn)
        return IndexRecord(*row)

    def update_index(
        self,
        conn: Connection,
        name: str,
        mappings: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> None:
        """Replace an index's mappings and/or settings."""
        sets, params = [], {"name": name}
        if mappings is not None:
            sets.append("mappings = CAST(:mappings AS jsonb)")
            params["mappings"] = json.dumps(mappings)
        if settings is not None:
            sets.append("settings = CAST(:settings AS jsonb)")
            params["settings"] = json.dumps(settings)
        if sets:
            conn.execute(
                text(
                    f"UPDATE {self.table(INDICES_TABLE)} SET {', '.join(sets)} "
                    "WHERE name = :name"
                ),
                params,
            )
            self._bump(conn)
        self._layouts.pop(name, None)

    def delete_index(self, conn: Connection, name: str) -> None:
        """Unregister an index (its aliases go with it)."""
        conn.execute(
            text(f"DELETE FROM {self.table(INDICES_TABLE)} WHERE name = :name"),
            {"name": name},
        )
        self._bump(conn)
        self._layouts.pop(name, None)

    def layout(self, record: IndexRecord) -> IndexLayout:
        """The translated layout of an index, cached per mapping version."""
        fingerprint = _fingerprint(record.mappings, record.settings)
        cached = self._layouts.get(record.name)
        if cached and cached[0] == fingerprint:
            return cached[1]
        layout = translate({"mappings": record.mappings, "settings": record.settings})
        self._layouts[record.name] = (fingerprint, layout)
        return layout

    # -- aliases -----------------------------------------------------------

    def aliases(self, conn: Connection) -> list[AliasRecord]:
        """All alias memberships."""
        return list(self._state(conn)[1])

    def add_alias(
        self,
        conn: Connection,
        alias: str,
        index_name: str,
        is_write_index: bool | None = None,
        filter: dict[str, Any] | None = None,
    ) -> None:
        """Add (or update) an alias membership."""
        conn.execute(
            text(
                f"INSERT INTO {self.table(ALIASES_TABLE)} "
                "(alias, index_name, is_write_index, filter) VALUES "
                "(:alias, :index_name, :is_write_index, CAST(:filter AS jsonb)) "
                "ON CONFLICT (alias, index_name) DO UPDATE SET "
                "is_write_index = EXCLUDED.is_write_index, filter = EXCLUDED.filter"
            ),
            {
                "alias": alias,
                "index_name": index_name,
                "is_write_index": is_write_index,
                "filter": json.dumps(filter) if filter is not None else None,
            },
        )
        self._bump(conn)

    def remove_alias(self, conn: Connection, alias: str, index_name: str) -> bool:
        """Remove an alias membership; return whether it existed."""
        result = conn.execute(
            text(
                f"DELETE FROM {self.table(ALIASES_TABLE)} "
                "WHERE alias = :alias AND index_name = :index_name"
            ),
            {"alias": alias, "index_name": index_name},
        )
        if result.rowcount:
            self._bump(conn)
        return result.rowcount > 0

    # -- templates ---------------------------------------------------------

    def templates(self, conn: Connection, kind: str) -> dict[str, dict[str, Any]]:
        """All templates of a kind (``legacy``, ``index`` or ``component``)."""
        rows = conn.execute(
            text(
                f"SELECT name, body FROM {self.table(TEMPLATES_TABLE)} "
                "WHERE kind = :kind ORDER BY name"
            ),
            {"kind": kind},
        )
        return {row.name: row.body for row in rows}

    def put_template(
        self, conn: Connection, kind: str, name: str, body: dict[str, Any]
    ) -> None:
        """Create or replace a template."""
        conn.execute(
            text(
                f"INSERT INTO {self.table(TEMPLATES_TABLE)} (kind, name, body) "
                "VALUES (:kind, :name, CAST(:body AS jsonb)) "
                "ON CONFLICT (kind, name) DO UPDATE SET body = EXCLUDED.body"
            ),
            {"kind": kind, "name": name, "body": json.dumps(body)},
        )

    def delete_template(self, conn: Connection, kind: str, name: str) -> bool:
        """Delete a template; return whether it existed."""
        result = conn.execute(
            text(
                f"DELETE FROM {self.table(TEMPLATES_TABLE)} "
                "WHERE kind = :kind AND name = :name"
            ),
            {"kind": kind, "name": name},
        )
        return result.rowcount > 0

    # -- name resolution ---------------------------------------------------

    def resolve(
        self,
        conn: Connection,
        expression: str | Iterable[str] | None,
        allow_missing: bool = False,
    ) -> list[str]:
        """Resolve an index expression to concrete index names.

        Supports ``_all``, ``*``, wildcards, comma-separated lists and
        aliases (which expand to their member indices).

        :raises opensearchpy.NotFoundError: for a missing concrete name, unless
            ``allow_missing``.
        """
        indices = self.indices(conn)
        members: dict[str, list[str]] = {}
        for record in self.aliases(conn):
            members.setdefault(record.alias, []).append(record.index_name)

        result: dict[str, None] = {}
        for token in split_names(expression):
            if token in ("_all", "*"):
                result.update(dict.fromkeys(indices))
            elif "*" in token or "?" in token:
                result.update(
                    dict.fromkeys(n for n in indices if fnmatch.fnmatchcase(n, token))
                )
                for alias, names in members.items():
                    if fnmatch.fnmatchcase(alias, token):
                        result.update(dict.fromkeys(names))
            elif token in indices:
                result[token] = None
            elif token in members:
                result.update(dict.fromkeys(members[token]))
            elif not allow_missing:
                raise index_not_found(token)
        return list(result)


def split_names(expression: str | Iterable[str] | None) -> list[str]:
    """Split ``"a,b"`` or ``["a", "b,c"]`` into names; ``None`` means all."""
    if expression is None:
        return ["_all"]
    parts = [expression] if isinstance(expression, str) else list(expression)
    names = [n.strip() for part in parts for n in part.split(",") if n.strip()]
    return names or ["_all"]
