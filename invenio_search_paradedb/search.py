"""Search APIs: ``search``, ``count``, ``scroll`` and ``delete_by_query``.

A search over several indices (an alias or a wildcard) compiles the query
once per index table, because field-to-column mappings differ, and combines
the per-table ``SELECT``s with ``UNION ALL``. A single-table search keeps the
plain ``SELECT … ORDER BY … LIMIT`` that ParadeDB can execute as a top-K scan.
"""

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from opensearchpy.exceptions import TransportError
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from ._logging import get_logger
from .aggs import _QUERY_CANCELED, Agg, Aggregator, AggTarget, parse_aggs
from .catalog import IndexRecord, split_names
from .ddl import SCROLLS_TABLE
from .exceptions import MapperParsingError, UnsupportedQueryError
from .mapping import IndexLayout, Kind
from .percolate import Percolator, contains_percolate
from .query import Params, QueryCompiler, combine
from .responses import search_error
from .source import filter_source, source_params

if TYPE_CHECKING:
    from .client import ParadeDBClient

log = get_logger()

MAX_RESULT_WINDOW = 10000
DEFAULT_TRACK_TOTAL_HITS = 10000

# Body keys that are accepted but have no effect.
_IGNORED_KEYS = {
    "highlight",
    "explain",
    "stored_fields",
    "docvalue_fields",
    "fields",
    "timeout",
    "terminate_after",
    "profile",
    "track_scores",
    "indices_boost",
    "stats",
}
_UNSUPPORTED_KEYS = {"collapse", "suggest", "rescore", "script_fields", "pit"}
_SORT_SQL_TYPES = {
    Kind.KEYWORD: "text",
    Kind.NUMBER: "numeric",
    Kind.DATE: "timestamptz",
    Kind.BOOLEAN: "integer",
}


def parse_duration(value: str) -> timedelta:
    """Parse ``5m``, ``30s``, ``1h``, ``2d`` or ``1000ms``."""
    m = re.fullmatch(r"(\d+)(ms|s|m|h|d)", str(value).strip())
    if not m:
        raise search_error(
            400, "illegal_argument_exception", f"failed to parse [{value}]"
        )
    amount, unit = int(m[1]), m[2]
    return {
        "ms": timedelta(milliseconds=amount),
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
    }[unit]


@dataclass
class SortKey:
    """One ``sort`` criterion."""

    field: str
    order: str = "asc"
    missing: Any = "_last"
    mode: str | None = None
    unmapped_type: str | None = None

    @property
    def desc(self) -> bool:
        """Descending order."""
        return self.order == "desc"


def parse_sort(sort: Any) -> list[SortKey]:
    """Normalise ``sort`` (string, list, ``field:order`` query parameter)."""
    if sort is None:
        return []
    items = sort if isinstance(sort, list) else [sort]
    keys: list[SortKey] = []
    for item in items:
        if isinstance(item, str):
            for part in item.split(","):
                name, _, order = part.strip().partition(":")
                default = "desc" if name == "_score" else "asc"
                keys.append(SortKey(name, (order or default).lower()))
        elif isinstance(item, dict):
            ((name, opts),) = item.items()
            if isinstance(opts, str):
                opts = {"order": opts}
            default = "desc" if name == "_score" else "asc"
            keys.append(
                SortKey(
                    name,
                    str(opts.get("order", default)).lower(),
                    opts.get("missing", "_last"),
                    opts.get("mode"),
                    opts.get("unmapped_type"),
                )
            )
    return keys


@dataclass
class _Target:
    record: IndexRecord
    layout: IndexLayout
    filters: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Plan:
    """A compiled search: per-table SQL plus ordering."""

    selects: list[str]
    counts: list[str]
    params: Params
    sort: list[SortKey]
    sort_types: list[str]
    score_sorted: bool
    # per table: (ordinal, target, compiler, predicate without post_filter)
    agg_targets: list[tuple[int, _Target, QueryCompiler, str, bool]] = field(
        default_factory=list
    )
    # percolate: (index, stored query id) -> matching document slots
    slots: dict[tuple[str, str], list[int]] = field(default_factory=dict)


class Searcher:
    """Run searches against ParadeDB-backed indices."""

    def __init__(self, client: "ParadeDBClient") -> None:
        """Bind to the parent client."""
        self.client = client
        self.catalog = client.catalog

    # -- targets -------------------------------------------------------------

    def targets(self, conn: Connection, expression: Any) -> list[_Target]:
        """Concrete indices for an index expression, with alias filters."""
        indices = self.catalog.indices(conn)
        aliases = self.catalog.aliases(conn)
        result: dict[str, _Target] = {}
        unfiltered: set[str] = set()
        for token in split_names(expression):
            direct = self.catalog.resolve(conn, token)
            members = [
                a
                for a in aliases
                if a.alias == token or (("*" in token) and fnmatchcase(a.alias, token))
            ]
            via_alias = {a.index_name for a in members}
            for name in direct:
                if name not in result:
                    record = indices[name]
                    result[name] = _Target(record, self.catalog.layout(record))
                if name not in via_alias:
                    unfiltered.add(name)
            for a in members:
                if a.filter is None:
                    unfiltered.add(a.index_name)
                elif a.index_name in result:
                    result[a.index_name].filters.append(a.filter)
        for name in unfiltered:
            result[name].filters = []
        return self._without_empty(conn, list(result.values()))

    def _without_empty(self, conn: Connection, targets: list[_Target]) -> list[_Target]:
        """Drop indices without documents from a multi-index search.

        Aliases often span several mapping versions of which only the newest
        holds documents (RDM's records alias: v2-v7). Empty indices add no
        hits or buckets, but searching several tables forces a UNION (no
        top-k scan) and SQL aggregations (no ParadeDB pushdown).
        """
        if len(targets) < 2:
            return targets
        checks = " UNION ALL ".join(
            f"(SELECT {i} AS i WHERE EXISTS "
            f"(SELECT 1 FROM {self.catalog.table(t.record.table_name)}))"
            for i, t in enumerate(targets)
        )
        filled = {row.i for row in conn.execute(text(checks))}
        # keep one index if all are empty, for mappings and empty aggregations
        return [t for i, t in enumerate(targets) if i in filled] or targets[:1]

    # -- compilation -------------------------------------------------------

    def _compile(
        self,
        targets: list[_Target],
        body: dict[str, Any],
        sort: list[SortKey],
        now: datetime,
        strict: bool,
        after_doc: tuple[int, int] | None = None,
    ) -> _Plan:
        """Compile the query for each target table.

        :param after_doc: ``(ordinal, seq_no)`` to continue a ``_doc``-sorted
            scan after; pushed into each table's ``WHERE``.
        """
        params = Params()
        compiled: list[tuple[int, _Target, str, list[tuple[str, str | None]]]] = []
        agg_targets: list[tuple[int, _Target, QueryCompiler, str, bool]] = []
        mapped = {
            key.field
            for key in sort
            for target in targets
            if (spec := target.layout.fields.get(key.field)) is not None
            and spec.kind is not Kind.IGNORED
        }
        sort_types: list[str | None] = [None] * len(sort)
        for ordinal, target in enumerate(targets):
            if after_doc is not None and ordinal < after_doc[0]:
                continue  # tables already scanned
            name = target.record.name
            compiler = QueryCompiler(
                target.layout,
                params,
                name,
                now,
                strict,
                table=self.catalog.table(target.record.table_name),
            )
            try:
                node = compiler.compile(body.get("query"))
                extra = [compiler.compile(f) for f in target.filters]
                post = (
                    compiler.compile(body["post_filter"])
                    if body.get("post_filter")
                    else None
                )
                self.client.fallback.query(compiler.fallbacks, name)
            except (UnsupportedQueryError, MapperParsingError) as exc:
                raise search_error(
                    400, "query_shard_exception", str(exc), index=name
                ) from exc
            if extra:
                node = combine([node], extra, [], [], 0)
            # aggregations see the query, but not the post_filter
            agg_node = node.with_all()
            agg_targets.append(
                (ordinal, target, compiler, agg_node.predicate(), agg_node.sql is None)
            )
            if post is not None:
                node = combine([node], [post], [], [], 0)
            node = node.with_all()
            # OpenSearch fails only the shards (indices) without a mapping for
            # a sort field and returns the others' hits; aliases often span
            # several mapping versions (e.g. rdmrecords v2-v7).
            keys = [
                self._sort_expr(target, key, params, key.field in mapped)
                for key in sort
            ]
            for i, (_, sql_type) in enumerate(keys):
                if sql_type is None:
                    continue
                if sort_types[i] not in (None, sql_type):
                    raise search_error(
                        400,
                        "illegal_argument_exception",
                        f"field [{sort[i].field}] has different types in the "
                        "searched indices",
                    )
                sort_types[i] = sql_type
            where = node.predicate()
            if after_doc is not None and ordinal == after_doc[0]:
                where += f" AND t.seq_no > {params.bind(after_doc[1], 'bigint')}"
            compiled.append((ordinal, target, where, keys))

        # keys unmapped in every index still need a type for UNION
        resolved = [t or "text" for t in sort_types]
        selects, counts = [], []
        for ordinal, target, where, keys in compiled:
            table = f"{self.catalog.table(target.record.table_name)} AS t"
            columns = [
                f"{ordinal} AS _ord",
                f"{params.bind(target.record.name, 'text')} AS _index",
                "t.id",
                "t.version",
                "t.seq_no",
                "t.doc",
                "pdb.score(t.id) AS _score",
            ]
            columns += [
                f"({expr})::{resolved[i]} AS k{i}" for i, (expr, _) in enumerate(keys)
            ]
            selects.append(f"SELECT {', '.join(columns)} FROM {table} WHERE {where}")
            counts.append(f"FROM {table} WHERE {where}")
        score_sorted = not sort or sort[0].field == "_score"
        return _Plan(selects, counts, params, sort, resolved, score_sorted, agg_targets)

    def _sort_expr(
        self,
        target: _Target,
        key: SortKey,
        params: Params,
        mapped_elsewhere: bool = False,
    ) -> tuple[str, str | None]:
        """SQL expression (and its type) for a sort key in one table."""
        if key.field == "_score":
            return "pdb.score(t.id)", "real"
        if key.field == "_doc":
            return "0", "integer"  # index order: ties are broken by _ord, seq_no
        if key.field == "_id":
            return 't.id COLLATE "C"', "text"
        if key.field == "_index":
            return params.bind(target.record.name), "text"
        spec = target.layout.fields.get(key.field)
        if spec is None or spec.kind is Kind.IGNORED:
            if key.unmapped_type is None and not mapped_elsewhere:
                raise search_error(
                    400,
                    "query_shard_exception",
                    f"No mapping found for [{key.field}] in order to sort on",
                    index=target.record.name,
                )
            return "NULL", None
        if spec.kind is Kind.TEXT:
            raise search_error(
                400,
                "illegal_argument_exception",
                f"Text fields are not optimised for operations that require "
                f"per-document field data like aggregations and sorting, so these "
                f"operations are disabled by default. Please use a keyword field "
                f"instead. Alternatively, set fielddata=true on [{key.field}]",
            )
        if spec.kind in (Kind.RANGE, Kind.PERCOLATOR):
            return "NULL", None
        sql_type = _SORT_SQL_TYPES[spec.kind]
        cast = {
            "text": "(x #>> '{}') COLLATE \"C\"",
            "numeric": "(x #>> '{}')::numeric",
            "timestamptz": "(x #>> '{}')::timestamptz",
            "integer": "(x #>> '{}')::boolean::int",
        }[sql_type]
        mode = key.mode or ("max" if key.desc else "min")
        agg = {"min": "min", "max": "max", "sum": "sum", "avg": "avg", "median": "avg"}
        if mode not in agg:
            raise search_error(
                400, "illegal_argument_exception", f"unknown sort mode [{mode}]"
            )
        if sql_type != "numeric" and mode not in ("min", "max"):
            mode = "max" if key.desc else "min"
        column = target.layout.sort_column(spec.path, mode)
        if column is not None and column.sql_type == sql_type:
            # a typed, indexed column: ParadeDB returns the top hits directly
            expr = f't."{column.column}"'
            if sql_type == "text":
                expr += ' COLLATE "C"'
            if key.missing not in ("_last", "_first", None):
                expr = f"COALESCE({expr}, {params.bind(str(key.missing), sql_type)})"
            return expr, sql_type
        path = params.bind(spec.path)
        value = f't."{spec.column}" -> {path}'
        expr = (
            f"(SELECT {agg[mode]}({cast}) FROM jsonb_array_elements("
            f"CASE jsonb_typeof({value}) WHEN 'array' THEN {value} "
            f"ELSE jsonb_build_array({value}) END) AS v(x))"
        )
        if key.missing not in ("_last", "_first", None):
            expr = f"COALESCE({expr}, {params.bind(str(key.missing), sql_type)})"
        return expr, sql_type

    @staticmethod
    def _order_by(plan: _Plan) -> str:
        parts = []
        for i, key in enumerate(plan.sort):
            if key.field == "_doc":
                continue
            direction = "DESC" if key.desc else "ASC"
            nulls = "NULLS FIRST" if key.missing == "_first" else "NULLS LAST"
            parts.append(f"k{i} {direction} {nulls}")
        if not plan.sort:
            parts.append("_score DESC")
        if [k.field for k in plan.sort] == ["_doc"]:
            # scans page by (_ord, seq_no) keyset: index (write) order, as
            # OpenSearch returns unsorted scans
            parts += ["_ord ASC", "seq_no ASC"]
        else:
            # ties in index order, like OpenSearch
            parts += ["_ord ASC", "seq_no ASC", 'id COLLATE "C" ASC']
        return ", ".join(parts)

    def _after_predicate(self, plan: _Plan, values: list[Any]) -> str:
        """``search_after``: rows strictly after ``values`` in sort order."""
        keys = [(i, k) for i, k in enumerate(plan.sort) if k.field != "_doc"]
        columns: list[tuple[str, bool, bool, str]] = [
            (f"k{i}", k.desc, k.missing == "_first", plan.sort_types[i])
            for i, k in keys
        ]
        if any(k.field == "_doc" for k in plan.sort) or len(values) > len(columns):
            columns += [
                ("_ord", False, False, "integer"),
                ("seq_no", False, False, "bigint"),
            ]
        if len(values) > len(columns):
            raise search_error(
                400,
                "illegal_argument_exception",
                "search_after has more values than sort fields",
            )
        clauses = []
        equal: list[str] = []
        for (column, desc, nulls_first, sql_type), value in zip(
            columns, values, strict=False
        ):
            v = self._sort_value_sql(plan.params, value, sql_type)
            if value is None:
                after = f"{column} IS NOT NULL" if nulls_first else "FALSE"
            else:
                op = "<" if desc else ">"
                after = f"{column} {op} {v}"
                if not nulls_first:
                    after = f"({after} OR {column} IS NULL)"
            clauses.append("(" + " AND ".join([*equal, after]) + ")")
            equal.append(f"{column} IS NOT DISTINCT FROM {v}")
        return " OR ".join(clauses) or "TRUE"

    @staticmethod
    def _sort_value_sql(params: Params, value: Any, sql_type: str) -> str:
        if value is None:
            return f"NULL::{sql_type}"
        if sql_type == "timestamptz" and isinstance(value, (int, float)):
            return (
                f"to_timestamp({params.bind(float(value) / 1000, 'double precision')})"
            )
        return params.bind(
            str(value) if not isinstance(value, bool) else int(value), sql_type
        )

    # -- execution -----------------------------------------------------------

    def run(
        self,
        conn: Connection,
        targets: list[_Target],
        body: dict[str, Any],
        size: int,
        offset: int,
        search_after: list[Any] | None,
        strict: bool,
        count: bool | int,
        min_score: float | None,
        now: datetime,
    ) -> tuple[list[Any], int | None, _Plan]:
        """Execute a compiled search; return rows, total and the plan."""
        sort = parse_sort(body.get("sort"))
        after_doc = None
        if search_after is not None and [k.field for k in sort] == ["_doc"]:
            # scan order: push the keyset into the tables, no wrapper needed
            try:
                ordinal, seq_no = (int(v) for v in search_after)
            except (TypeError, ValueError) as exc:
                # also a scroll started by a version that paged by id
                raise search_error(
                    400, "illegal_argument_exception", "invalid search_after for _doc"
                ) from exc
            after_doc = (ordinal, seq_no)
            search_after = None
        plan = self._compile(targets, body, sort, now, strict, after_doc)
        if not plan.selects:
            return [], 0 if count else None, plan
        order = self._order_by(plan)
        union = " UNION ALL ".join(f"({s})" for s in plan.selects)
        conditions = []
        if min_score is not None:
            conditions.append(f"_score >= {plan.params.bind(float(min_score))}")
        if search_after is not None:
            conditions.append(self._after_predicate(plan, search_after))
        if len(plan.selects) == 1 and not conditions:
            source = plan.selects[0]
        elif not conditions:
            # each index returns its own top hits (from the index where
            # ParadeDB can), merged below
            limit = plan.params.bind(offset + size)
            branches = " UNION ALL ".join(
                f"({s} ORDER BY {order} LIMIT {limit})" for s in plan.selects
            )
            source = f"SELECT * FROM ({branches}) AS r"
        else:
            # MATERIALIZED keeps PostgreSQL from folding the outer conditions
            # into the scans, which ParadeDB's score() does not support.
            where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
            source = f"WITH r AS MATERIALIZED ({union}) SELECT * FROM r{where}"
        sql = (
            f"{source} ORDER BY {order} "
            f"LIMIT {plan.params.bind(size)} OFFSET {plan.params.bind(offset)}"
        )
        rows = conn.execute(text(sql), plan.params.values).all() if size > 0 else []
        total = None
        if count is not False:
            # count(*) stops early when only a capped total is wanted
            columns = "pdb.score(t.id) AS _score" if min_score is not None else "1"
            count_union = " UNION ALL ".join(
                f"(SELECT {columns} {c})" for c in plan.counts
            )
            score_filter = (
                f" WHERE _score >= {plan.params.bind(float(min_score))}"
                if min_score is not None
                else ""
            )
            cap = ""
            if count is not True:
                cap = f" LIMIT {plan.params.bind(int(count) + 1)}"
            total = conn.execute(
                text(
                    "SELECT count(*) FROM (SELECT 1 FROM "
                    f"({count_union}) AS c{score_filter}{cap}) AS n"
                ),
                plan.params.values,
            ).scalar_one()
        return rows, total, plan

    @staticmethod
    def _hit(
        row: Any, plan: _Plan, includes: Any, excludes: Any, version: bool, seq_no: bool
    ) -> dict[str, Any]:
        hit: dict[str, Any] = {
            "_index": row._index,
            "_id": row.id,
            "_score": float(row._score) if plan.score_sorted else None,
        }
        if version:
            hit["_version"] = row.version
        if seq_no:
            hit["_seq_no"] = row.seq_no
            hit["_primary_term"] = 1
        source = filter_source(row.doc, includes, excludes)
        if source is not None:
            hit["_source"] = source
        slots = plan.slots.get((row._index, row.id))
        if slots is not None:
            hit["fields"] = {"_percolator_document_slot": slots}
        if plan.sort:
            values = []
            for i, key in enumerate(plan.sort):
                if key.field == "_doc":
                    values.append(row._ord)
                    continue
                value = getattr(row, f"k{i}")
                if isinstance(value, datetime):
                    value = int(value.timestamp() * 1000)
                elif isinstance(value, Decimal):
                    value = (
                        int(value)
                        if value == value.to_integral_value()
                        else float(value)
                    )
                elif key.field == "_score" and value is not None:
                    value = float(value)
                values.append(value)
            if any(k.field == "_doc" for k in plan.sort):
                values.append(row.seq_no)
            hit["sort"] = values
        return hit

    def search(
        self, index: Any, body: dict[str, Any] | None, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Search: the ``search`` API without scroll handling.

        A search the database cancels (``statement_timeout``) fails like a
        query OpenSearch rejects, ``query_shard_exception`` (400), which
        InvenioRDM reports as an invalid query instead of an internal error.
        """
        try:
            return self._search(index, body, params)
        except DBAPIError as exc:
            if getattr(exc.orig, "pgcode", None) != _QUERY_CANCELED:
                raise
            reason = (
                "the search took longer than the database's statement_timeout "
                "and was cancelled; queries that run in SQL (e.g. exists or "
                "field:* on text fields) are slow over many documents"
            )
            log.warning(
                "search cancelled",
                index=str(index),
                cause="statement_timeout",
                error=str(exc.orig).splitlines()[0],
            )
            raise search_error(400, "query_shard_exception", reason) from exc

    def _search(
        self, index: Any, body: dict[str, Any] | None, params: dict[str, Any]
    ) -> dict[str, Any]:
        start = time.monotonic()
        body = dict(body or {})
        if params.get("q"):
            body["query"] = {
                "query_string": {
                    "query": params["q"],
                    "default_operator": params.get("default_operator", "or"),
                    **({"default_field": params["df"]} if params.get("df") else {}),
                }
            }
        for key in (
            "size",
            "from",
            "sort",
            "track_total_hits",
            "version",
            "seq_no_primary_term",
            "search_after",
            "min_score",
        ):
            if params.get(key) is not None:
                body[key] = params[key]
        if params.get("from_") is not None:
            body["from"] = params["from_"]
        if any(
            k in params for k in ("_source", "_source_includes", "_source_excludes")
        ):
            body["_source"] = _merge_source_param(body.get("_source"), params)

        strict = self.client.strict
        for key in list(body):
            if key in _UNSUPPORTED_KEYS:
                if strict:
                    raise search_error(
                        400,
                        "parsing_exception",
                        f"[{key}] is not supported by ParadeDB",
                    )
                body.pop(key)
        try:
            aggs = parse_aggs(body.pop("aggs", None) or body.pop("aggregations", None))
        except UnsupportedQueryError as exc:
            if strict:
                raise search_error(400, "parsing_exception", str(exc)) from exc
            log.warning("unsupported aggregation ignored", error=str(exc))
            aggs = []

        size = int(body.get("size", 10))
        offset = int(body.get("from", 0))
        if size < 0 or offset < 0:
            raise search_error(
                400, "illegal_argument_exception", "[from] and [size] must be positive"
            )
        if params.get("scroll") is None and offset + size > MAX_RESULT_WINDOW:
            raise search_error(
                400,
                "illegal_argument_exception",
                f"Result window is too large, from + size must be less than or equal "
                f"to: [{MAX_RESULT_WINDOW}] but was [{offset + size}]",
            )
        track = body.get("track_total_hits", DEFAULT_TRACK_TOTAL_HITS)
        includes, excludes = source_params(body)
        now = datetime.now(UTC)
        with self.catalog.begin() as conn:
            targets = self.targets(conn, index)
            slots: dict[tuple[str, str], list[int]] = {}
            if contains_percolate(body.get("query")):
                percolator = Percolator(
                    conn,
                    targets,
                    lambda t: self.catalog.table(t.record.table_name),
                    now,
                    strict,
                    self._fetch_source,
                )
                try:
                    body["query"] = percolator.rewrite(body["query"])
                except UnsupportedQueryError as exc:
                    raise search_error(400, "query_shard_exception", str(exc)) from exc
                slots = percolator.slots
            rows, total, plan = self.run(
                conn,
                targets,
                body,
                size,
                offset,
                body.get("search_after"),
                strict,
                track if isinstance(track, bool) else int(track),
                body.get("min_score"),
                now,
            )
            plan.slots = slots
            response = self._response(
                rows,
                total,
                plan,
                track,
                includes,
                excludes,
                bool(body.get("version")),
                bool(body.get("seq_no_primary_term")),
                len(targets),
                start,
            )
            self._inner_hits(
                conn, targets, body.get("query"), response["hits"]["hits"], now
            )
            if aggs:
                try:
                    response["aggregations"] = self._aggregate(conn, plan, aggs, now)
                except UnsupportedQueryError as exc:
                    raise search_error(
                        400, "illegal_argument_exception", str(exc)
                    ) from exc
            if params.get("scroll") is not None:
                response["_scroll_id"] = self._open_scroll(
                    conn,
                    [t.record.name for t in targets],
                    body,
                    size,
                    rows,
                    plan,
                    params["scroll"],
                    total,
                    now,
                )
        return response

    def _inner_hits(
        self,
        conn: Connection,
        targets: list[_Target],
        query: Any,
        hits: list[dict[str, Any]],
        now: datetime,
    ) -> None:
        """Attach ``inner_hits`` of ``has_child`` clauses to the hits."""
        clauses = [c for c in _find_clauses(query, "has_child") if c.get("inner_hits")]
        if not clauses or not hits:
            return
        by_target = {t.record.name: t for t in targets}
        for clause in clauses:
            options = clause["inner_hits"]
            name = options.get("name", clause.get("type", "inner"))
            size = int(options.get("size", 3))
            offset = int(options.get("from", 0))
            includes, excludes = source_params(options)
            for index_name in {h["_index"] for h in hits}:
                target = by_target[index_name]
                ids = [h["_id"] for h in hits if h["_index"] == index_name]
                children = self._children(
                    conn, target, clause, ids, size, offset, options, now
                )
                for hit in hits:
                    if hit["_index"] != index_name:
                        continue
                    total, rows = children.get(hit["_id"], (0, []))
                    inner = []
                    for row in rows:
                        child = {"_index": index_name, "_id": row.id, "_score": None}
                        source = filter_source(row.doc, includes, excludes)
                        if source is not None:
                            child["_source"] = source
                        inner.append(child)
                    hit.setdefault("inner_hits", {})[name] = {
                        "hits": {
                            "total": {"value": total, "relation": "eq"},
                            "max_score": None,
                            "hits": inner,
                        }
                    }

    def _children(
        self,
        conn: Connection,
        target: _Target,
        clause: dict[str, Any],
        parent_ids: list[str],
        size: int,
        offset: int,
        options: dict[str, Any],
        now: datetime,
    ) -> dict[str, tuple[int, list[Any]]]:
        """Matching children per parent: ``(total, rows of the page)``."""
        params = Params()
        table = self.catalog.table(target.record.table_name)
        compiler = QueryCompiler(
            target.layout, params, target.record.name, now, self.client.strict, table
        )
        paths = compiler._join_paths()
        if paths is None:
            return {}
        relation, parent, _ = paths
        predicate = compiler.compile(
            clause.get("query") or {"match_all": {}}
        ).predicate()
        orders = []
        for key in parse_sort(options.get("sort")):
            expr, _ = self._sort_expr(target, key, params)
            nulls = "NULLS FIRST" if key.missing == "_first" else "NULLS LAST"
            orders.append(f"({expr}) {'DESC' if key.desc else 'ASC'} {nulls}")
        orders += ["t.seq_no ASC", "t.id"]
        rows = conn.execute(
            text(
                f"SELECT * FROM (SELECT {parent} AS parent_key, t.id, t.doc, "
                f"row_number() OVER (PARTITION BY {parent} "
                f"ORDER BY {', '.join(orders)}) AS rn, "
                f"count(*) OVER (PARTITION BY {parent}) AS total "
                f"FROM {table} AS t WHERE {predicate} "
                f"AND {relation} = {params.bind(str(clause.get('type', '')))} "
                f"AND {parent} = ANY({params.bind(parent_ids, 'text[]')})) AS c "
                f"WHERE rn > {offset} AND rn <= {offset + size} ORDER BY rn"
            ),
            params.values,
        ).all()
        result: dict[str, tuple[int, list[Any]]] = {}
        for row in rows:
            total, page = result.setdefault(row.parent_key, (row.total, []))
            page.append(row)
        return result

    def _fetch_source(self, index: str, doc_id: str) -> dict[str, Any] | None:
        """``_source`` of a document (for percolating by index and id)."""
        try:
            return self.client.get(index=index, id=doc_id).get("_source")
        except TransportError as exc:
            if exc.status_code == 404:
                return None
            raise

    def _aggregate(
        self, conn: Connection, plan: _Plan, aggs: list[Agg], now: datetime
    ) -> dict[str, Any]:
        """Evaluate aggregations over the documents the query matched."""
        targets = []
        tables: dict[int, tuple[str, str]] = {}
        for ordinal, target, compiler, where, pure in plan.agg_targets:
            table = self.catalog.table(target.record.table_name)
            tables[ordinal] = (target.record.name, table)

            def compile_filter(
                query: dict[str, Any], c: QueryCompiler = compiler
            ) -> str:
                return c.compile(query).predicate()

            targets.append(
                AggTarget(
                    ordinal,
                    target.record.name,
                    table,
                    target.layout,
                    where,
                    compile_filter,
                    pure,
                )
            )

        def fetch_docs(keys: list[tuple[int, str]]) -> dict[tuple[int, str], Any]:
            by_table: dict[int, list[str]] = {}
            for ordinal, doc_id in keys:
                by_table.setdefault(ordinal, []).append(doc_id)
            docs = {}
            for ordinal, ids in by_table.items():
                name, table = tables[ordinal]
                for row in conn.execute(
                    text(f"SELECT id, doc, version FROM {table} WHERE id = ANY(:ids)"),
                    {"ids": ids},
                ):
                    docs[(ordinal, row.id)] = (name, row.doc, row.version)
            return docs

        return Aggregator(
            conn,
            targets,
            plan.params,
            now,
            fetch_docs,
            pushdown=self.client.aggregation_pushdown,
            policy=self.client.fallback,
        ).run(aggs)

    def _response(
        self,
        rows: list[Any],
        total: int | None,
        plan: _Plan,
        track: Any,
        includes: Any,
        excludes: Any,
        version: bool,
        seq_no: bool,
        shards: int,
        start: float,
    ) -> dict[str, Any]:
        hits = [self._hit(r, plan, includes, excludes, version, seq_no) for r in rows]
        scores = [h["_score"] for h in hits if h["_score"] is not None]
        hits_body: dict[str, Any] = {}
        if total is not None:
            limit = None if track is True else int(track)
            if limit is not None and total > limit:
                hits_body["total"] = {"value": limit, "relation": "gte"}
            else:
                hits_body["total"] = {"value": total, "relation": "eq"}
        hits_body["max_score"] = max(scores) if scores else None
        hits_body["hits"] = hits
        shard_count = max(shards, 1)
        return {
            "took": int((time.monotonic() - start) * 1000),
            "timed_out": False,
            "_shards": {
                "total": shard_count,
                "successful": shard_count,
                "skipped": 0,
                "failed": 0,
            },
            "hits": hits_body,
        }

    # -- scroll ------------------------------------------------------------

    def _scrolls_table(self) -> str:
        return self.catalog.table(SCROLLS_TABLE)

    def _open_scroll(
        self,
        conn: Connection,
        indices: list[str],
        body: dict[str, Any],
        size: int,
        rows: list[Any],
        plan: _Plan,
        keep_alive: str,
        total: int | None,
        now: datetime,
    ) -> str:
        table = self._scrolls_table()
        conn.execute(text(f"DELETE FROM {table} WHERE expires_at < now()"))
        scroll_id = base64_id()
        state = {
            "indices": indices,
            "body": {
                k: v for k, v in body.items() if k not in ("from", "search_after")
            },
            "size": size,
            "offset": int(body.get("from", 0)) + len(rows),
            "after": (
                self._hit(rows[-1], plan, False, None, False, False).get("sort")
                if rows and plan.sort
                else None
            ),
            "total": total,
            "now": now.isoformat(),
            "slots": [[i, d, s] for (i, d), s in plan.slots.items()],
        }
        conn.execute(
            text(
                f"INSERT INTO {table} (id, state, expires_at) "
                "VALUES (:id, CAST(:s AS jsonb), :e)"
            ),
            {
                "id": scroll_id,
                "s": json.dumps(state),
                "e": now + parse_duration(keep_alive),
            },
        )
        return scroll_id

    def scroll(self, scroll_id: str, keep_alive: str | None) -> dict[str, Any]:
        """Next page of a scroll."""
        start = time.monotonic()
        with self.catalog.begin() as conn:
            conn.execute(text("SET LOCAL paradedb.planner_warnings = off"))
            table = self._scrolls_table()
            row = conn.execute(
                text(
                    f"SELECT state FROM {table} "
                    "WHERE id = :id AND expires_at >= now() FOR UPDATE"
                ),
                {"id": scroll_id},
            ).one_or_none()
            if row is None:
                raise search_error(
                    404,
                    "search_context_missing_exception",
                    f"No search context found for id [{scroll_id}]",
                )
            state = row.state
            body = state["body"]
            indices = self.catalog.indices(conn)
            targets = [
                _Target(indices[n], self.catalog.layout(indices[n]))
                for n in state["indices"]
                if n in indices
            ]
            keyset = state["after"] is not None and any(
                k.field == "_doc" for k in parse_sort(body.get("sort"))
            )
            rows, _, plan = self.run(
                conn,
                targets,
                body,
                state["size"],
                0 if keyset else state["offset"],
                state["after"] if keyset else None,
                self.client.strict,
                False,
                body.get("min_score"),
                datetime.fromisoformat(state["now"]),
            )
            plan.slots = {(i, d): s for i, d, s in state.get("slots", [])}
            includes, excludes = source_params(body)
            response = self._response(
                rows,
                state["total"],
                plan,
                True,
                includes,
                excludes,
                bool(body.get("version")),
                bool(body.get("seq_no_primary_term")),
                len(targets),
                start,
            )
            if rows:
                state["offset"] += len(rows)
                if plan.sort:
                    state["after"] = response["hits"]["hits"][-1].get("sort")
            conn.execute(
                text(
                    f"UPDATE {table} SET state = CAST(:s AS jsonb), "
                    "expires_at = CASE WHEN :ttl IS NULL THEN expires_at "
                    "ELSE now() + CAST(:ttl AS interval) END WHERE id = :id"
                ),
                {
                    "s": json.dumps(state),
                    "ttl": (
                        f"{parse_duration(keep_alive).total_seconds()} seconds"
                        if keep_alive
                        else None
                    ),
                    "id": scroll_id,
                },
            )
        response["_scroll_id"] = scroll_id
        return response

    def clear_scroll(self, scroll_ids: list[str] | None) -> dict[str, Any]:
        """Free scroll contexts (``None`` or ``_all`` frees all)."""
        with self.catalog.begin() as conn:
            table = self._scrolls_table()
            if not scroll_ids or "_all" in scroll_ids:
                result = conn.execute(text(f"DELETE FROM {table}"))
            else:
                result = conn.execute(
                    text(f"DELETE FROM {table} WHERE id = ANY(:ids)"),
                    {"ids": scroll_ids},
                )
        return {"succeeded": True, "num_freed": result.rowcount}

    # -- count / delete_by_query ---------------------------------------------

    def count(
        self, index: Any, body: dict[str, Any] | None, params: dict[str, Any]
    ) -> int:
        """Number of matching documents."""
        body = {"query": (body or {}).get("query")}
        if params.get("q"):
            body["query"] = {"query_string": {"query": params["q"]}}
        with self.catalog.begin() as conn:
            targets = self.targets(conn, index)
            _, total, _ = self.run(
                conn,
                targets,
                body,
                0,
                0,
                None,
                self.client.strict,
                True,
                (body or {}).get("min_score"),
                datetime.now(UTC),
            )
        return total or 0

    def delete_by_query(self, index: Any, body: dict[str, Any]) -> dict[str, Any]:
        """Delete all matching documents."""
        start = time.monotonic()
        deleted = 0
        now = datetime.now(UTC)
        with self.catalog.begin() as conn:
            for target in self.targets(conn, index):
                params = Params()
                compiler = QueryCompiler(
                    target.layout,
                    params,
                    target.record.name,
                    now,
                    self.client.strict,
                    table=self.catalog.table(target.record.table_name),
                )
                try:
                    node = compiler.compile(body.get("query"))
                except (UnsupportedQueryError, MapperParsingError) as exc:
                    raise search_error(400, "query_shard_exception", str(exc)) from exc
                node = node.with_all()
                table = self.catalog.table(target.record.table_name)
                result = conn.execute(
                    text(
                        f"DELETE FROM {table} WHERE id IN "
                        f"(SELECT t.id FROM {table} AS t WHERE {node.predicate()})"
                    ),
                    params.values,
                )
                deleted += result.rowcount
        return {
            "took": int((time.monotonic() - start) * 1000),
            "timed_out": False,
            "total": deleted,
            "deleted": deleted,
            "batches": 1,
            "version_conflicts": 0,
            "noops": 0,
            "retries": {"bulk": 0, "search": 0},
            "throttled_millis": 0,
            "requests_per_second": -1.0,
            "throttled_until_millis": 0,
            "failures": [],
        }


def base64_id() -> str:
    """A random scroll id."""
    return uuid.uuid4().hex + uuid.uuid4().hex


def _merge_source_param(current: Any, params: dict[str, Any]) -> Any:
    includes, excludes = source_params(
        {
            "_source": params.get("_source", current),
            **{
                k: params[k]
                for k in ("_source_includes", "_source_excludes")
                if k in params
            },
        }
    )
    if includes is False:
        return False
    return {"includes": includes or [], "excludes": excludes or []}


def _find_clauses(query: Any, name: str) -> list[dict[str, Any]]:
    """All clauses of a query type, anywhere in a query."""
    found: list[dict[str, Any]] = []
    if isinstance(query, dict):
        for key, value in query.items():
            if key == name and isinstance(value, dict):
                found.append(value)
            found.extend(_find_clauses(value, name))
    elif isinstance(query, list):
        for item in query:
            found.extend(_find_clauses(item, name))
    return found
