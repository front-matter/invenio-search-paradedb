"""The ``client.indices`` namespace: index, alias, mapping and template APIs.

Implements the subset of ``opensearchpy.client.IndicesClient`` that
invenio-search, its CLI and the InvenioRDM v14 modules call.
"""

import time
from collections.abc import Iterable
from copy import deepcopy
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from opensearchpy.exceptions import NotFoundError, TransportError
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, ProgrammingError

from ._logging import get_logger
from .catalog import IndexRecord, split_names
from .ddl import (
    add_columns_ddl,
    bm25_index_ddl,
    create_table_ddl,
    drop_bm25_index_ddl,
    drop_seq_ddl,
    drop_table_ddl,
    pg_name,
    quote_ident,
)
from .exceptions import (
    MapperParsingError,
    MappingConflictError,
    UnsupportedMappingError,
)
from .mapping import (
    FIELD_NAMES_SETTING,
    SORT_FIELDS_SETTING,
    IndexLayout,
    column_value,
    sort_fields,
    translate,
)
from .responses import ack, api, search_error, shards
from .templates import (
    field_paths,
    find_field,
    merge_mappings,
    merge_settings,
    normalize_settings,
    resolve_templates,
)

if TYPE_CHECKING:
    from .client import ParadeDBClient

log = get_logger()

_INVALID_NAME_CHARS = set('\\/*?"<>| ,#:')
REPROJECT_BATCH_SIZE = 500

# Settings that only make sense for a Lucene cluster; accepted and stored.
_STATIC_SETTINGS = ("analysis", "number_of_shards")


def validate_index_name(name: str) -> None:
    """Apply OpenSearch's index naming rules.

    :raises opensearchpy.RequestError: ``invalid_index_name_exception``.
    """
    reason = None
    if not name or name in (".", ".."):
        reason = "must not be empty, '.' or '..'"
    elif name != name.lower():
        reason = "must be lowercase"
    elif name[0] in "-_+":
        reason = "must not start with '_', '-', or '+'"
    elif _INVALID_NAME_CHARS & set(name):
        reason = "must not contain the following characters " + " ".join(
            sorted(_INVALID_NAME_CHARS)
        )
    elif len(name.encode()) > 255:
        reason = "index name is too long"
    if reason:
        raise search_error(
            400,
            "invalid_index_name_exception",
            f"Invalid index name [{name}], {reason}",
            index=name,
        )


def _json_path(source: str) -> str:
    """A lax SQL/JSON path that selects ``source`` (dotted) in a document."""
    parts = []
    for part in source.split("."):
        escaped = part.replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'."{escaped}"')
    return "lax $" + "".join(parts)


def _copy_targets(mappings: dict[str, Any]) -> set[str]:
    targets: set[str] = set()

    def walk(props: dict[str, Any]) -> None:
        for definition in props.values():
            copy_to = definition.get("copy_to")
            if copy_to:
                targets.update([copy_to] if isinstance(copy_to, str) else copy_to)
            walk(definition.get("properties", {}))

    walk(mappings.get("properties", {}))
    return targets


class IndicesClient:
    """OpenSearch ``indices`` API on top of the ParadeDB catalog."""

    def __init__(self, client: "ParadeDBClient") -> None:
        """Bind to the parent client."""
        self.client = client
        self.catalog = client.catalog

    # -- create / delete / exists / get -------------------------------------

    @api
    def create(
        self, index: str, body: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Create an index, applying matching templates.

        :raises opensearchpy.RequestError: if the name is invalid or taken, or
            the mapping cannot be translated.
        """
        validate_index_name(index)
        with self.catalog.begin() as conn:
            self._create(conn, index, body or {})
        return ack(shards_acknowledged=True, index=index)

    def _create(self, conn: Connection, name: str, body: dict[str, Any]) -> IndexRecord:
        catalog = self.catalog
        if catalog.get_index(conn, name) is not None:
            raise search_error(
                400,
                "resource_already_exists_exception",
                f"index [{name}] already exists",
                index=name,
            )
        if any(a.alias == name for a in catalog.aliases(conn)):
            raise search_error(
                400,
                "invalid_index_name_exception",
                f"Invalid index name [{name}], already exists as alias",
                index=name,
            )
        settings, mappings, aliases, _ = resolve_templates(
            name,
            catalog.templates(conn, "legacy"),
            catalog.templates(conn, "index"),
            catalog.templates(conn, "component"),
        )
        settings = merge_settings(settings, normalize_settings(body.get("settings")))
        if FIELD_NAMES_SETTING not in (settings.get("index") or {}).get("paradedb", {}):
            # new indices list their documents' text fields (exists queries)
            settings = merge_settings(
                settings, {"index": {"paradedb": {FIELD_NAMES_SETTING: True}}}
            )
        if self.client.sort_fields and not sort_fields(settings):
            settings = merge_settings(
                settings,
                {"index": {"paradedb": {SORT_FIELDS_SETTING: self.client.sort_fields}}},
            )
        try:
            mappings = merge_mappings(
                mappings, body.get("mappings") or {}, strict=False
            )
            layout = translate({"mappings": mappings, "settings": settings})
        except (UnsupportedMappingError, MappingConflictError) as exc:
            raise search_error(400, "mapper_parsing_exception", str(exc)) from exc
        aliases.update(body.get("aliases") or {})

        table = pg_name(name)
        try:
            with conn.begin_nested():
                record = catalog.insert_index(conn, name, table, mappings, settings)
                for statement in create_table_ddl(
                    catalog.schema, table, layout.columns, _sort_types(layout)
                ):
                    conn.execute(text(statement))
        except (IntegrityError, ProgrammingError) as exc:
            # A concurrent create of the same index, or a table name collision.
            raise search_error(
                400,
                "resource_already_exists_exception",
                f"index [{name}] already exists",
                index=name,
            ) from exc
        for alias, alias_body in aliases.items():
            self._add_alias(conn, name, alias, alias_body or {})
        for warning in layout.warnings:
            log.debug("mapping translated with loss", index=name, detail=warning)
        log.info("index created", index=name, table=table, columns=list(layout.columns))
        return record

    @api
    def delete(self, index: str | list[str], **kwargs: Any) -> dict[str, Any]:
        """Delete indices (by name or wildcard; not through an alias)."""
        with self.catalog.begin() as conn:
            indices = self.catalog.indices(conn)
            aliases = {a.alias for a in self.catalog.aliases(conn)}
            for token in split_names(index):
                if token in aliases and token not in indices:
                    raise search_error(
                        400,
                        "illegal_argument_exception",
                        f"The provided expression [{token}] matches an alias, "
                        "specify the corresponding concrete indices instead.",
                    )
            for name in self.catalog.resolve(conn, index):
                record = indices[name]
                self._drop(conn, record)
                self.catalog.delete_index(conn, name)
                log.info("index deleted", index=name)
        return ack()

    def _drop(self, conn: Connection, record: IndexRecord) -> None:
        """Drop an index's table and sequence."""
        conn.execute(text(drop_table_ddl(self.catalog.schema, record.table_name)))
        conn.execute(text(drop_seq_ddl(self.catalog.schema, record.table_name)))

    @api
    def exists(self, index: str | list[str], **kwargs: Any) -> bool:
        """Whether all given indices or aliases exist."""
        with self.catalog.begin() as conn:
            try:
                return bool(self.catalog.resolve(conn, index))
            except TransportError as exc:
                if exc.status_code == 404:
                    return False
                raise

    @api
    def get(self, index: str | list[str], **kwargs: Any) -> dict[str, Any]:
        """Aliases, mappings and settings of indices."""
        with self.catalog.begin() as conn:
            names = self.catalog.resolve(conn, index)
            indices = self.catalog.indices(conn)
            aliases = self._aliases_by_index(conn)
            return {
                name: {
                    "aliases": aliases.get(name, {}),
                    "mappings": deepcopy(indices[name].mappings),
                    "settings": self._settings_view(indices[name]),
                }
                for name in names
            }

    def _settings_view(self, record: IndexRecord) -> dict[str, Any]:
        settings = deepcopy(record.settings)
        index = settings.setdefault("index", {})
        index.setdefault("number_of_shards", "1")
        index.setdefault("number_of_replicas", "0")
        index["provided_name"] = record.name
        index["uuid"] = record.uuid
        index["creation_date"] = str(int(record.created_at.timestamp() * 1000))
        return settings

    # -- refresh / flush ---------------------------------------------------

    @api
    def refresh(self, index: str | list[str] | None = None, **kwargs: Any) -> dict:
        """No-op: PostgreSQL commits are immediately visible to ParadeDB."""
        self._check_exists(index)
        return shards()

    @api
    def flush(self, index: str | list[str] | None = None, **kwargs: Any) -> dict:
        """No-op: committed data is durable."""
        self._check_exists(index)
        return shards()

    def _check_exists(self, index: str | list[str] | None) -> None:
        if index is None:
            return
        with self.catalog.begin() as conn:
            self.catalog.resolve(conn, index)

    # -- mappings ----------------------------------------------------------

    @api
    def get_mapping(
        self, index: str | list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Mappings of indices."""
        with self.catalog.begin() as conn:
            indices = self.catalog.indices(conn)
            return {
                name: {"mappings": deepcopy(indices[name].mappings)}
                for name in self.catalog.resolve(conn, index)
            }

    @api
    def get_field_mapping(
        self,
        fields: str | list[str],
        index: str | list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Mappings of individual fields (wildcards allowed)."""
        patterns = split_names(fields)
        result: dict[str, Any] = {}
        with self.catalog.begin() as conn:
            indices = self.catalog.indices(conn)
            for name in self.catalog.resolve(conn, index):
                mappings = indices[name].mappings
                found: dict[str, Any] = {}
                for path in field_paths(mappings):
                    if not any(_wildcard_match(path, p) for p in patterns):
                        continue
                    hit = find_field(mappings, path)
                    if hit:
                        leaf, definition = hit
                        found[path] = {
                            "full_name": path,
                            "mapping": {leaf: deepcopy(definition)},
                        }
                result[name] = {"mappings": found}
        return result

    @api
    def put_mapping(
        self,
        body: dict[str, Any],
        index: str | list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Add fields to the mappings of indices.

        Existing fields may gain multi-fields but not change type or
        analysis. Rows that contain the new fields are re-projected; a new
        analyzer adds a projection column and rebuilds the BM25 index.
        """
        with self.catalog.begin() as conn:
            for name in self.catalog.resolve(conn, index):
                self._put_mapping(conn, name, body)
        return ack()

    def _put_mapping(self, conn: Connection, name: str, body: dict[str, Any]) -> None:
        catalog = self.catalog
        record = catalog.get_index(conn, name, for_update=True)
        assert record is not None
        try:
            mappings = merge_mappings(record.mappings, body, strict=True)
            new_layout = translate({"mappings": mappings, "settings": record.settings})
        except (MappingConflictError, UnsupportedMappingError) as exc:
            raise search_error(400, "illegal_argument_exception", str(exc)) from exc
        if mappings == record.mappings:
            return
        old_layout = catalog.layout(record)
        changed = {
            path
            for path, spec in new_layout.fields.items()
            if old_layout.fields.get(path) != spec
        }
        if changed & _copy_targets(mappings):
            sources = None  # values copied from anywhere: re-project all rows
        else:
            sources = sorted({new_layout.fields[p].source for p in changed})
        missing, count = self._sync_columns(conn, record, new_layout, sources)
        catalog.update_index(conn, name, mappings=mappings)
        log.info(
            "mapping updated",
            index=name,
            new_fields=sorted(changed),
            new_columns=missing,
            reprojected=count,
        )

    def _sync_columns(
        self,
        conn: Connection,
        record: IndexRecord,
        layout: IndexLayout,
        sources: list[str] | None,
    ) -> tuple[list[str], int]:
        """Bring an index's table up to ``layout``.

        Adds missing projection and sort columns, re-projects the rows that
        contain ``sources`` (all rows if ``None`` or if columns were added),
        and rebuilds the BM25 index when columns were added.

        :returns: The added columns and the number of re-projected rows.
        """
        catalog = self.catalog
        existing = self._projection_columns(conn, record.table_name)
        types = layout.column_types()
        missing = {c: t for c, t in types.items() if c not in existing}
        if missing:
            conn.execute(text(drop_bm25_index_ddl(catalog.schema, record.table_name)))
            conn.execute(
                text(add_columns_ddl(catalog.schema, record.table_name, missing))
            )
            sources = None
        count = (
            self._reproject(conn, record, layout, sources)
            if sources is None or sources
            else 0
        )
        if missing:
            conn.execute(
                text(
                    bm25_index_ddl(
                        catalog.schema,
                        record.table_name,
                        layout.columns,
                        _sort_types(layout),
                    )
                )
            )
        return list(missing), count

    def _projection_columns(self, conn: Connection, table: str) -> set[str]:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = :table "
                "AND (column_name LIKE 'f\\_%' OR column_name LIKE 's\\_%')"
            ),
            {"schema": self.catalog.schema, "table": table},
        )
        return {row.column_name for row in rows}

    def _reproject(
        self,
        conn: Connection,
        record: IndexRecord,
        layout: IndexLayout,
        sources: list[str] | None,
    ) -> int:
        """Recompute projection columns, for rows containing ``sources``."""
        table = self.catalog.table(record.table_name)
        condition, params = (
            ("TRUE", {}) if sources is None else _source_condition(sources)
        )
        types = layout.column_types()
        columns = list(types)
        assignments = ", ".join(
            f"{quote_ident(c)} = CAST(:{c} AS {types[c]})" for c in columns
        )
        update = text(f"UPDATE {table} SET {assignments} WHERE id = :id")
        select = text(
            f"SELECT id, doc FROM {table} WHERE {condition} AND id > :last "
            "ORDER BY id LIMIT :limit"
        )
        last, count = "", 0
        while True:
            rows = conn.execute(
                select, {**params, "last": last, "limit": REPROJECT_BATCH_SIZE}
            ).all()
            if not rows:
                return count
            batch = []
            for row in rows:
                try:
                    projections, _ = layout.project(row.doc)
                except MapperParsingError as exc:
                    raise search_error(
                        400,
                        "mapper_parsing_exception",
                        f"document [{row.id}] cannot be indexed with the new "
                        f"mapping: {exc.reason}",
                    ) from exc
                values: dict[str, Any] = {"id": row.id}
                for c in columns:
                    values[c] = column_value(types[c], projections.get(c))
                batch.append(values)
            conn.execute(update, batch)
            count += len(rows)
            last = rows[-1].id

    # -- settings ----------------------------------------------------------

    @api
    def get_settings(
        self, index: str | list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Settings of indices."""
        with self.catalog.begin() as conn:
            indices = self.catalog.indices(conn)
            return {
                name: {"settings": self._settings_view(indices[name])}
                for name in self.catalog.resolve(conn, index)
            }

    @api
    def put_settings(
        self,
        body: dict[str, Any],
        index: str | list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Update dynamic settings (stored; most have no effect)."""
        update = normalize_settings(body)
        static = [k for k in _STATIC_SETTINGS if k in update["index"]]
        if static:
            raise search_error(
                400,
                "illegal_argument_exception",
                f"Can't update non dynamic settings [{', '.join(static)}] "
                "for open indices",
            )
        with self.catalog.begin() as conn:
            names = list(self.catalog.resolve(conn, index))
        for name in names:
            self._put_index_settings(name, update)
        return ack()

    def _put_index_settings(self, name: str, update: dict[str, Any]) -> None:
        """Apply settings to one index, re-projecting documents as needed.

        Without new columns, documents are re-projected in batches of their
        own transactions before the settings take effect, so that a large
        index isn't written in one transaction (pg_search keeps a
        transaction's index changes in memory; the server can run out).
        Documents written meanwhile are re-projected once more after
        transactions that may have used the old settings have ended.
        """
        catalog = self.catalog
        with catalog.begin() as conn:
            record = catalog.get_index(conn, name)
            assert record is not None
            settings = merge_settings(record.settings, update)
            layout = translate({"mappings": record.mappings, "settings": settings})
            # documents with newly listed text fields get their list
            listed = layout.field_names - catalog.layout(record).field_names
            sources = sorted({layout.fields[p].source for p in listed})
            sort_changed = sort_fields(settings) != sort_fields(record.settings)
            needs_columns = bool(
                set(layout.column_types())
                - self._projection_columns(conn, record.table_name)
            )
            table = catalog.table(record.table_name)
            start = conn.execute(
                text(f"SELECT coalesce(max(seq_no), 0) FROM {table}")
            ).scalar_one()
        if needs_columns or not (sort_changed or sources):
            # new columns (DDL, BM25 rebuild) or nothing to re-project: one
            # transaction, as before
            with catalog.begin() as conn:
                record = catalog.get_index(conn, name, for_update=True)
                assert record is not None
                settings = merge_settings(record.settings, update)
                if sort_changed or sources:
                    added, count = self._sync_columns(conn, record, layout, sources)
                    log.info(
                        "settings applied",
                        index=name,
                        new_columns=added,
                        field_names=sorted(listed),
                        reprojected=count,
                    )
                catalog.update_index(conn, name, settings=settings)
            return
        condition, params = ("TRUE", {}) if sort_changed else _source_condition(sources)
        count = self._reproject_batches(record, layout, condition, params)
        with catalog.begin() as conn:
            current = catalog.get_index(conn, name, for_update=True)
            assert current is not None
            if (current.settings, current.mappings) != (
                record.settings,
                record.mappings,
            ):
                raise search_error(
                    409,
                    "concurrent_modification_exception",
                    f"index [{name}] changed while its settings were applied",
                    index=name,
                )
            catalog.update_index(conn, name, settings=settings)
        with catalog.engine.connect() as conn:
            applied = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        self._wait_for_transactions(before=applied)
        count += self._reproject_batches(
            record, layout, "t.seq_no > :start", {"start": start}
        )
        log.info(
            "settings applied",
            index=name,
            field_names=sorted(listed),
            reprojected=count,
        )

    def _reproject_batches(
        self,
        record: IndexRecord,
        layout: IndexLayout,
        condition: str,
        params: dict[str, Any],
    ) -> int:
        """Re-project the rows matching ``condition``, a transaction per batch.

        A row written again since it was read (another ``seq_no``) is left
        as it is: its writer projected it.
        """
        table = self.catalog.table(record.table_name)
        types = layout.column_types()
        columns = list(types)
        assignments = ", ".join(
            f"{quote_ident(c)} = CAST(:{c} AS {types[c]})" for c in columns
        )
        update = text(
            f"UPDATE {table} SET {assignments} WHERE id = :id AND seq_no = :seq_no"
        )
        select = text(
            f"SELECT t.id, t.seq_no, t.doc FROM {table} AS t WHERE {condition} "
            "AND t.id > :last ORDER BY t.id LIMIT :limit"
        )
        last, count = "", 0
        while True:
            with self.catalog.begin() as conn:
                rows = conn.execute(
                    select, {**params, "last": last, "limit": REPROJECT_BATCH_SIZE}
                ).all()
                if not rows:
                    return count
                batch = []
                for row in rows:
                    try:
                        projections, _ = layout.project(row.doc)
                    except MapperParsingError as exc:
                        raise search_error(
                            400,
                            "mapper_parsing_exception",
                            f"document [{row.id}] cannot be indexed with the new "
                            f"settings: {exc.reason}",
                        ) from exc
                    values: dict[str, Any] = {"id": row.id, "seq_no": row.seq_no}
                    for c in columns:
                        values[c] = column_value(types[c], projections.get(c))
                    batch.append(values)
                conn.execute(update, batch)
            count += len(rows)
            last = rows[-1].id

    def _wait_for_transactions(self, before: Any, timeout: float = 120.0) -> None:
        """Wait until the transactions that started ``before`` have ended.

        Writers among them may have used the old settings. Polls
        pg_stat_activity (there is no event to wait for); gives up with a
        warning after ``timeout`` seconds, e.g. for a session left idle in a
        transaction.
        """
        deadline = time.monotonic() + timeout
        while True:
            with self.catalog.engine.connect() as conn:
                running = conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() AND xact_start < :before"
                    ),
                    {"before": before},
                ).scalar_one()
            if not running:
                return
            if time.monotonic() > deadline:
                log.warning(
                    "settings applied while older transactions still run",
                    transactions=running,
                )
                return
            time.sleep(0.2)

    # -- aliases -----------------------------------------------------------

    def _aliases_by_index(self, conn: Connection) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for record in self.catalog.aliases(conn):
            result.setdefault(record.index_name, {})[record.alias] = record.body()
        return result

    def _add_alias(
        self, conn: Connection, index: str, alias: str, body: dict[str, Any]
    ) -> None:
        if self.catalog.get_index(conn, alias) is not None:
            raise search_error(
                400,
                "invalid_alias_name_exception",
                f"Invalid alias name [{alias}]: an index or data stream exists "
                "with the same name as the alias",
            )
        is_write = body.get("is_write_index")
        if is_write:
            others = [
                a.index_name
                for a in self.catalog.aliases(conn)
                if a.alias == alias and a.index_name != index and a.is_write_index
            ]
            if others:
                raise search_error(
                    400,
                    "illegal_state_exception",
                    f"alias [{alias}] has more than one write index "
                    f"[{', '.join([*others, index])}]",
                )
        self.catalog.add_alias(conn, alias, index, is_write, body.get("filter"))

    @api
    def put_alias(
        self,
        index: str | list[str],
        name: str,
        body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Add indices to an alias."""
        with self.catalog.begin() as conn:
            for index_name in self.catalog.resolve(conn, index):
                for alias in split_names(name):
                    self._add_alias(conn, index_name, alias, body or {})
        return ack()

    @api
    def delete_alias(
        self, index: str | list[str], name: str | list[str], **kwargs: Any
    ) -> dict[str, Any]:
        """Remove indices from aliases."""
        with self.catalog.begin() as conn:
            names = set(self.catalog.resolve(conn, index))
            patterns = split_names(name)
            removed = 0
            for record in self.catalog.aliases(conn):
                if record.index_name in names and any(
                    _wildcard_match(record.alias, p) for p in patterns
                ):
                    removed += self.catalog.remove_alias(
                        conn, record.alias, record.index_name
                    )
            if not removed:
                raise search_error(
                    404,
                    "aliases_not_found_exception",
                    f"aliases [{','.join(patterns)}] missing",
                    **{"resource.type": "aliases", "resource.id": ",".join(patterns)},
                )
        return ack()

    @api
    def get_alias(
        self,
        index: str | list[str] | None = None,
        name: str | list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Aliases per index, filtered by index and/or alias name."""
        with self.catalog.begin() as conn:
            names = self.catalog.resolve(conn, index)
            by_index = self._aliases_by_index(conn)
        if name is None:
            return {n: {"aliases": by_index.get(n, {})} for n in names}

        patterns = split_names(name)
        result: dict[str, Any] = {}
        found: set[str] = set()
        for n in names:
            matched = {
                alias: body
                for alias, body in by_index.get(n, {}).items()
                if any(_wildcard_match(alias, p) for p in patterns)
            }
            if matched:
                result[n] = {"aliases": matched}
                found.update(matched)
        missing = [p for p in patterns if "*" not in p and p not in found]
        if missing:
            # OpenSearch returns the aliases it found next to the error.
            reason = f"alias [{','.join(missing)}] missing"
            raise NotFoundError(404, reason, {**result, "error": reason, "status": 404})
        return result

    @api
    def exists_alias(
        self,
        name: str | list[str],
        index: str | list[str] | None = None,
        **kwargs: Any,
    ) -> bool:
        """Whether the given aliases exist (on the given indices)."""
        patterns = split_names(name)
        with self.catalog.begin() as conn:
            try:
                names = set(self.catalog.resolve(conn, index))
            except TransportError as exc:
                if exc.status_code == 404:
                    return False
                raise
            aliases = {
                a.alias for a in self.catalog.aliases(conn) if a.index_name in names
            }
        return all(any(_wildcard_match(a, p) for a in aliases) for p in patterns)

    @api
    def update_aliases(self, body: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        """Apply ``add``, ``remove`` and ``remove_index`` actions atomically."""
        with self.catalog.begin() as conn:
            for action in body.get("actions", []):
                ((op, args),) = action.items()
                indices = _plural(args, "index", "indices")
                names = self.catalog.resolve(conn, indices)
                if op == "remove_index":
                    for name in names:
                        record = self.catalog.get_index(conn, name)
                        assert record is not None
                        self._drop(conn, record)
                        self.catalog.delete_index(conn, name)
                    continue
                aliases = _plural(args, "alias", "aliases")
                for name in names:
                    for alias in aliases:
                        if op == "add":
                            self._add_alias(conn, name, alias, args)
                        elif op == "remove":
                            if not self.catalog.remove_alias(conn, alias, name):
                                if args.get("must_exist"):
                                    raise search_error(
                                        404,
                                        "aliases_not_found_exception",
                                        f"aliases [{alias}] missing",
                                    )
                        else:
                            raise search_error(
                                400,
                                "illegal_argument_exception",
                                f"unknown alias action [{op}]",
                            )
        return ack()

    # -- templates ---------------------------------------------------------

    def _put(self, kind: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.catalog.begin() as conn:
            self.catalog.put_template(conn, kind, name, body)
        log.info("template stored", kind=kind, template=name)
        return ack()

    def _get(self, kind: str, name: str | None) -> dict[str, dict[str, Any]]:
        with self.catalog.begin() as conn:
            templates = self.catalog.templates(conn, kind)
        if name is None:
            return templates
        patterns = split_names(name)
        found = {
            n: t
            for n, t in templates.items()
            if any(_wildcard_match(n, p) for p in patterns)
        }
        if not found:
            raise search_error(
                404,
                "resource_not_found_exception",
                f"{'index ' if kind == 'index' else ''}template matching "
                f"[{name}] not found",
            )
        return found

    def _delete(self, kind: str, name: str) -> dict[str, Any]:
        with self.catalog.begin() as conn:
            if not self.catalog.delete_template(conn, kind, name):
                raise search_error(
                    404,
                    "index_template_missing_exception",
                    f"index_template [{name}] missing",
                )
        return ack()

    def _exists(self, kind: str, name: str) -> bool:
        try:
            self._get(kind, name)
        except TransportError as exc:
            if exc.status_code == 404:
                return False
            raise
        return True

    @api
    def put_template(self, name: str, body: dict[str, Any], **kwargs: Any) -> dict:
        """Create or replace a legacy index template."""
        return self._put("legacy", name, body)

    @api
    def get_template(self, name: str | None = None, **kwargs: Any) -> dict:
        """Legacy index templates by name."""
        return self._get("legacy", name)

    @api
    def exists_template(self, name: str, **kwargs: Any) -> bool:
        """Whether a legacy index template exists."""
        return self._exists("legacy", name)

    @api
    def delete_template(self, name: str, **kwargs: Any) -> dict:
        """Delete a legacy index template."""
        return self._delete("legacy", name)

    @api
    def put_index_template(
        self, name: str, body: dict[str, Any], **kwargs: Any
    ) -> dict:
        """Create or replace a composable index template."""
        return self._put("index", name, body)

    @api
    def get_index_template(self, name: str | None = None, **kwargs: Any) -> dict:
        """Composable index templates."""
        return {
            "index_templates": [
                {"name": n, "index_template": t}
                for n, t in self._get("index", name).items()
            ]
        }

    @api
    def exists_index_template(self, name: str, **kwargs: Any) -> bool:
        """Whether a composable index template exists."""
        return self._exists("index", name)

    @api
    def delete_index_template(self, name: str, **kwargs: Any) -> dict:
        """Delete a composable index template."""
        return self._delete("index", name)


def _wildcard_match(value: str, pattern: str) -> bool:
    return pattern in ("_all", "*") or fnmatchcase(value, pattern)


def _plural(args: dict[str, Any], singular: str, plural: str) -> list[str]:
    value: Iterable[str] | str | None = args.get(plural, args.get(singular))
    if value is None:
        raise search_error(
            400, "action_request_validation_exception", f"[{singular}] is required"
        )
    return split_names(value)


def _sort_types(layout: IndexLayout) -> dict[str, str]:
    return {c: sort.sql_type for c, sort in layout.sort_columns.items()}


def _source_condition(sources: list[str]) -> tuple[str, dict[str, Any]]:
    """SQL: the document contains one of ``sources`` (JSON paths)."""
    params = {f"p{i}": _json_path(source) for i, source in enumerate(sources)}
    clauses = [f"jsonb_path_exists(doc, CAST(:{p} AS jsonpath))" for p in params]
    return "(" + " OR ".join(clauses) + ")", params
