"""OpenSearch aggregations on ParadeDB.

Two evaluation strategies, chosen per top-level aggregation:

* **ParadeDB pushdown** (``pdb.agg``): Tantivy's Elasticsearch-style
  aggregations on fast fields, executed inside the ParadeDB scan. Used for
  trees of ``terms``, ``range``, ``histogram`` and metric aggregations on a
  single index. This is the fast path for facets.
* **SQL**: everything else (``date_histogram`` with calendar intervals or on
  ``date_range`` fields, ``filter``/``filters``, ``top_hits``, partitioned
  ``terms``, normalised keywords, several indices, …). The matched documents
  are materialised once in a temporary table holding just the aggregated
  values; every bucket aggregation produces a temporary table of
  ``(row, parent keys…, key)`` and metrics are ``GROUP BY`` queries over it.

Both produce OpenSearch's response format.
"""

import itertools
import json
import re
import zlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from ._logging import get_logger
from .datemath import _apply, _round_down, parse_time_zone, resolve, strftime
from .exceptions import UnsupportedQueryError
from .fallback import FallbackPolicy
from .mapping import RANGE_IRREGULAR, FieldSpec, Kind
from .query import Params, normalize_keyword
from .source import filter_source, source_params

log = get_logger()

BUCKET_TYPES = {
    "terms",
    "date_histogram",
    "histogram",
    "range",
    "date_range",
    "filter",
    "filters",
    "missing",
    "nested",
    "reverse_nested",
}
METRIC_TYPES = {
    "sum",
    "avg",
    "min",
    "max",
    "value_count",
    "cardinality",
    "stats",
    "percentiles",
    "top_hits",
}
_PUSHDOWN_SAVEPOINT = "paradedb_agg"
_SQL_SAVEPOINT = "paradedb_sql_agg"  # SQL aggregations within the limits
_QUERY_CANCELED = "57014"  # statement_timeout

# date_histogram on a date_range field: ParadeDB counts the range starts and
# ends per bucket (range aggregations over the buckets' boundaries)
_RANGE_HISTOGRAM_PARAMS = {
    "field",
    "calendar_interval",
    "fixed_interval",
    "interval",
    "format",
    "min_doc_count",
    "time_zone",
    "extended_bounds",
    "order",
}
_RANGE_HISTOGRAM_UNITS = {"year", "quarter", "month"}
_RANGE_HISTOGRAM_SPAN = (1900, 2100)  # years; widened to the dates found
_RANGE_HISTOGRAM_MAX_BUCKETS = 5_000  # beyond, the histogram goes to SQL
# a pushed-down result that is not complete; SQL evaluates the aggregation
_INCOMPLETE: Any = object()

# Tantivy fails a terms aggregation with ``include``/``exclude`` when a
# segment has no values for the field ("str_dict_column must exist for string
# column", pg_search 0.27.1). For these tables (remembered per process) the
# aggregation asks for all buckets and the keys are filtered here.
_FILTER_KEYS_HERE: set[str] = set()

# Spans (first, last year) range date histograms were widened to, per table,
# field and interval (remembered per process): later searches start with
# them instead of paying two more round trips to widen again.
_KNOWN_SPANS: dict[tuple[str, str, str], tuple[int, int]] = {}
_ALL_TERMS = 65_000  # Tantivy's default bucket limit


class _Incomplete(Exception):
    """A pushed-down result that is not complete (see :data:`_INCOMPLETE`)."""


# Bucket aggregations the SQL engine evaluates in one statement when they
# have no sub-aggregations (filters need temporary tables).
_DIRECT_TYPES = {
    "terms",
    "histogram",
    "date_histogram",
    "range",
    "date_range",
    "missing",
}

_PUSHDOWN_TYPES = {
    "terms",
    "range",
    "histogram",
    "sum",
    "avg",
    "min",
    "max",
    "value_count",
    "cardinality",
    "stats",
}
_HAS = "x <> 'null'::jsonb"  # a JSON value that is not null
_PG_EPOCH_US = 946684800 * 1_000_000  # ParadeDB dates: µs since 2000-01-01
_CALENDAR = {
    "minute": "minute",
    "1m": "minute",
    "hour": "hour",
    "1h": "hour",
    "day": "day",
    "1d": "day",
    "week": "week",
    "1w": "week",
    "month": "month",
    "1M": "month",
    "quarter": "quarter",
    "1q": "quarter",
    "year": "year",
    "1y": "year",
}
_STEP = {
    "minute": ("+", 1, "m"),
    "hour": ("+", 1, "h"),
    "day": ("+", 1, "d"),
    "week": ("+", 1, "w"),
    "month": ("+", 1, "M"),
    "quarter": ("+", 3, "M"),
    "year": ("+", 1, "y"),
}
_FIXED = re.compile(r"^(\d+)(ms|s|m|h|d)$")
_FIXED_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}


@dataclass
class Agg:
    """One aggregation of the request tree."""

    name: str
    type: str
    params: dict[str, Any]
    children: list["Agg"] = field(default_factory=list)
    meta: dict[str, Any] | None = None

    @property
    def is_bucket(self) -> bool:
        """Whether the aggregation creates buckets."""
        return self.type in BUCKET_TYPES


def parse_aggs(aggs: dict[str, Any] | None) -> list[Agg]:
    """Parse an ``aggs`` request.

    :raises UnsupportedQueryError: for unknown aggregation types.
    """
    result = []
    for name, body in (aggs or {}).items():
        body = dict(body)
        children = parse_aggs(body.pop("aggs", None) or body.pop("aggregations", None))
        meta = body.pop("meta", None)
        if len(body) != 1:
            raise UnsupportedQueryError(f"aggregation [{name}] must have one type")
        ((agg_type, params),) = body.items()
        if agg_type not in BUCKET_TYPES | METRIC_TYPES:
            raise UnsupportedQueryError(f"aggregation [{agg_type}] is not supported")
        if agg_type not in BUCKET_TYPES and children:
            raise UnsupportedQueryError(
                f"aggregator [{name}] of type [{agg_type}] cannot accept "
                "sub-aggregations"
            )
        result.append(Agg(name, agg_type, params or {}, children, meta))
    return result


@dataclass
class AggTarget:
    """One index table: its layout, name, ordinal and query predicate."""

    ordinal: int
    name: str
    table: str
    layout: Any
    where: str
    compile_filter: Callable[[dict[str, Any]], str]
    pure: bool = True  # the query has no SQL predicates (pdb.agg needs that)


# -- value formatting ----------------------------------------------------------


def _java_format(fmt: str | None) -> Callable[[datetime], str]:
    """``key_as_string`` formatter for a Java/OpenSearch date format."""
    if not fmt or fmt in (
        "strict_date_optional_time",
        "date_optional_time",
        "strict_date_optional_time||epoch_millis",
    ):
        return (
            lambda d: strftime(d, "%Y-%m-%dT%H:%M:%S.")
            + f"{d.microsecond // 1000:03d}"
            + (
                "Z"
                if d.utcoffset() == timedelta(0)
                else d.strftime("%z")[:3] + ":" + d.strftime("%z")[3:]
            )
        )
    if fmt == "epoch_millis":
        return lambda d: str(int(d.timestamp() * 1000))
    fmt = fmt.split("||")[0]
    pattern = fmt
    for java, py in (
        ("yyyy", "%Y"),
        ("MM", "%m"),
        ("dd", "%d"),
        ("HH", "%H"),
        ("mm", "%M"),
        ("ss", "%S"),
    ):
        pattern = pattern.replace(java, py)
    pattern = pattern.replace("'T'", "T")
    if "SSS" in pattern:
        before, after = pattern.split("SSS", 1)
        return (
            lambda d: strftime(d, before)
            + f"{d.microsecond // 1000:03d}"
            + strftime(d, after)
        )
    return lambda d: strftime(d, pattern)


def _epoch_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _number(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def _date_value(value: datetime | None, fmt: Any) -> dict[str, Any]:
    if value is None:
        return {"value": None}
    return {"value": float(_epoch_ms(value)), "value_as_string": fmt(value)}


# -- the aggregator ------------------------------------------------------------


class Aggregator:
    """Evaluate aggregations for one search request."""

    def __init__(
        self,
        conn: Connection,
        targets: list[AggTarget],
        params: Params,
        now: datetime,
        fetch_docs: Callable[[list[tuple[int, str]]], dict[tuple[int, str], Any]],
        pushdown: bool = True,
        policy: FallbackPolicy | None = None,
    ) -> None:
        """Bind the aggregator to the matched documents of a search.

        :param pushdown: Use ``pdb.agg`` where possible.
        :param policy: Reports and bounds aggregations computed in SQL.
        """
        self.pushdown = pushdown
        self.policy = policy or FallbackPolicy()
        self._refusal = ""  # ParadeDB's last error, for the fallback report
        self.conn = conn
        self.targets = targets
        self.params = params
        self.now = now
        self.fetch_docs = fetch_docs
        self._tmp = 0
        self._values: dict[tuple[str, str], str] = {}  # (field, part) -> column
        self._filters: dict[int, str] = {}
        self._need_score = False
        self._used: set[str] | None = None  # value columns of one aggregation
        self._filter_here = False  # terms keys filtered here, not by Tantivy
        self._all_keys: set[int] = set()  # terms aggs (ids) asked for all keys
        self._spans: dict[str, tuple[int, int]] = {}  # widened histogram spans

    # -- public --------------------------------------------------------------

    def run(self, aggs: list[Agg]) -> dict[str, Any]:
        """Evaluate all aggregations; return the ``aggregations`` response."""
        result: dict[str, Any] = {}
        if not self.targets:
            return {a.name: self._empty(a) for a in aggs}
        pushdown = [a for a in aggs if self._can_push_down(a)]
        sql = [a for a in aggs if a not in pushdown]
        if self.pushdown:
            for cause, names in self._sql_causes(sql).items():
                self.policy.aggregations(names, cause, self._index)
        if pushdown:
            pushed, refused = self._push_down_safely(pushdown)
            result.update(pushed)
            widen = [
                a
                for a in pushdown
                if a.type == "date_histogram" and result.get(a.name) is _INCOMPLETE
            ]
            if widen and self._widen_spans(widen):
                again, _ = self._push_down_safely(widen)
                result.update(again)
            incomplete = [a for a in pushdown if result.get(a.name) is _INCOMPLETE]
            self.policy.aggregations(
                [a.name for a in refused],
                f"ParadeDB refused them: {self._refusal}",
                self._index,
                expected=False,
            )
            self.policy.aggregations(
                [a.name for a in incomplete],
                "ParadeDB's result is incomplete",
                self._index,
                expected=False,
            )
            # results ParadeDB refused or could not give in full go to SQL
            sql = [*sql, *refused, *incomplete]
        if sql:
            result.update(self._run_sql(sql))
        return {a.name: result[a.name] for a in aggs}

    @property
    def _index(self) -> str:
        return ",".join(t.name for t in self.targets)

    def _sql_causes(self, aggs: list[Agg]) -> dict[str, list[str]]:
        """Why aggregations aren't pushed down: cause -> names."""
        causes: dict[str, list[str]] = {}
        for agg in aggs:
            if len(self.targets) != 1:
                cause = "the search spans several indices"
            elif not self.targets[0].pure:
                cause = "the query runs in SQL"
            elif agg.meta:
                cause = "meta is not supported by ParadeDB"
            else:
                cause = f"[{agg.type}] with these options is not supported by ParadeDB"
            causes.setdefault(cause, []).append(agg.name)
        return causes

    def _run_sql(self, aggs: list[Agg]) -> dict[str, Any]:
        """Evaluate ``aggs`` in SQL, within the policy's limits.

        Over more matched documents than ``max_rows``, or past ``timeout``,
        the aggregations are returned empty. A savepoint undoes the timeout
        and the temporary tables afterwards.
        """
        limits = self.policy.max_rows is not None or self.policy.timeout_ms
        if limits:
            matched = self._start_sql_limits()
            if matched is not None:
                self.conn.execute(text(f"ROLLBACK TO SAVEPOINT {_SQL_SAVEPOINT}"))
                self.policy.limited(
                    [a.name for a in aggs],
                    "exceed SEARCH_PARADEDB_FALLBACK_MAX_ROWS (over "
                    f"{self.policy.max_rows:,} matching documents in SQL)",
                    self._index,
                )
                return {a.name: self._empty(a) for a in aggs}
        try:
            result = self._evaluate_sql(aggs)
        except DBAPIError as exc:
            if not limits or getattr(exc.orig, "pgcode", None) != _QUERY_CANCELED:
                raise
            self.conn.execute(text(f"ROLLBACK TO SAVEPOINT {_SQL_SAVEPOINT}"))
            self.policy.limited(
                [a.name for a in aggs],
                "exceed SEARCH_PARADEDB_FALLBACK_TIMEOUT (over "
                f"{self.policy.timeout_ms} ms in SQL)",
                self._index,
            )
            return {a.name: self._empty(a) for a in aggs}
        if limits:
            self.conn.execute(text(f"ROLLBACK TO SAVEPOINT {_SQL_SAVEPOINT}"))
        return result

    def _start_sql_limits(self) -> int | None:
        """Set the savepoint and the timeout, and count matched documents.

        Returns the count if it exceeds ``max_rows``, else ``None``.
        """
        timeout = self.policy.timeout_ms
        columns = ["s.setting"]
        if timeout:
            # never raise a lower statement_timeout of the session
            columns.append(
                "set_config('statement_timeout', CASE WHEN s.setting::bigint = 0 "
                f"OR s.setting::bigint > {timeout} THEN '{timeout}' "
                "ELSE s.setting END, true)"
            )
        cap = self.policy.max_rows
        if cap is not None:
            matched = " UNION ALL ".join(
                f"(SELECT 1 FROM {t.table} AS t WHERE {t.where})" for t in self.targets
            )
            columns.append(
                f"(SELECT count(*) FROM (SELECT 1 FROM ({matched}) AS m "
                f"LIMIT {int(cap) + 1}) AS c)"
            )
        row = self.conn.execute(
            text(
                f"SAVEPOINT {_SQL_SAVEPOINT}; SELECT {', '.join(columns)} "
                "FROM pg_settings AS s WHERE s.name = 'statement_timeout'"
            ),
            self.params.values,
        ).one()
        if cap is not None and row[-1] > cap:
            return int(row[-1])
        return None

    def _evaluate_sql(self, aggs: list[Agg]) -> dict[str, Any]:
        """Evaluate ``aggs`` with the SQL engine."""
        result: dict[str, Any] = {}
        direct = [a for a in aggs if a.type in _DIRECT_TYPES and not a.children]
        if direct:
            result.update(self._evaluate_direct(direct))
        rest = [a for a in aggs if a not in direct]
        if rest:
            self._collect(rest)
            self._materialise()
            for agg in rest:
                values = self._evaluate(agg, "_aggm", [])
                result[agg.name] = values.get((), self._empty(agg))
        return result

    # -- field helpers -------------------------------------------------------

    def _spec(self, target: AggTarget, name: str) -> FieldSpec | None:
        spec = target.layout.fields.get(name)
        if spec is None or spec.kind is Kind.IGNORED:
            return None
        if spec.kind is Kind.TEXT:
            raise UnsupportedQueryError(
                f"Text fields are not optimised for operations that require "
                f"per-document field data like aggregations and sorting, so these "
                f"operations are disabled by default. Please use a keyword field "
                f"instead. Alternatively, set fielddata=true on [{name}]"
            )
        return spec

    def _field_spec(self, name: str) -> FieldSpec | None:
        """The field's spec in the first index that maps it."""
        for target in self.targets:
            spec = self._spec(target, name)
            if spec is not None:
                return spec
        return None

    # -- pushdown ------------------------------------------------------------

    def _can_push_down(self, agg: Agg) -> bool:
        if (
            not self.pushdown
            or len(self.targets) != 1
            or not self.targets[0].pure
            or agg.meta
        ):
            return False
        return self._pushable(agg, self.targets[0])

    def _pushable(self, agg: Agg, target: AggTarget) -> bool:
        if agg.type == "date_histogram":
            return self._range_histogram_pushable(agg, target)
        if agg.type not in _PUSHDOWN_TYPES:
            return False
        spec = self._spec(target, agg.params.get("field", ""))
        if spec is None or spec.tokenizer.kind != "literal":
            return False
        p = agg.params
        if set(p) - {
            "field",
            "size",
            "order",
            "min_doc_count",
            "include",
            "exclude",
            "missing",
            "ranges",
            "interval",
            "keyed",
            "precision_threshold",
            "shard_size",
            "format",
        }:
            return False
        missing = p.get("missing")
        if isinstance(missing, bool) or not isinstance(
            missing, (str, int, float, type(None))
        ):
            return False
        if agg.type == "terms":
            if spec.kind not in (Kind.KEYWORD, Kind.NUMBER, Kind.BOOLEAN):
                return False
            for key in ("include", "exclude"):
                value = p.get(key, "")
                # lists match exact values, as in OpenSearch
                exact = isinstance(value, list) and spec.kind is Kind.KEYWORD
                if not isinstance(value, str) and not (
                    exact and all(isinstance(v, str) for v in value)
                ):
                    return False
            if p.get("min_doc_count", 1) < 1 or p.get("keyed"):
                return False
            order = p.get("order")
            if order is not None and (
                not isinstance(order, dict)
                or len(order) != 1
                or next(iter(order))
                not in ("_count", "_key", *(c.name for c in agg.children))
            ):
                return False
        elif agg.type in ("range", "histogram"):
            if spec.kind is not Kind.NUMBER or p.get("keyed"):
                return False
        elif agg.type in ("min", "max"):
            if spec.kind not in (Kind.NUMBER, Kind.DATE):
                return False
        elif agg.type in ("sum", "avg", "stats") and spec.kind is not Kind.NUMBER:
            return False
        return all(self._pushable(c, target) for c in agg.children)

    def _range_histogram_pushable(self, agg: Agg, target: AggTarget) -> bool:
        """A ``date_histogram`` on a ``date_range`` field, without sub-aggs.

        For calendar years, quarters and months ParadeDB counts the range
        starts and ends per bucket; :meth:`_range_histogram` derives how many
        ranges overlap each bucket.
        """
        spec = self._spec(target, agg.params.get("field", ""))
        if (
            spec is None
            or spec.type != "date_range"
            or spec.nested_path
            or agg.children
            or set(agg.params) - _RANGE_HISTOGRAM_PARAMS
        ):
            return False
        try:
            kind, unit = self._interval(agg)
        except UnsupportedQueryError:
            return False
        return kind == "calendar" and unit in _RANGE_HISTOGRAM_UNITS

    def _tantivy(self, agg: Agg, target: AggTarget) -> dict[str, Any]:
        spec = self._spec(target, agg.params["field"])
        assert spec is not None
        p = {
            k: v
            for k, v in agg.params.items()
            if k not in ("shard_size", "format", "precision_threshold")
        }
        p["field"] = spec.index_field
        if self._wants_all_keys(agg):
            # all keys; _fix_tantivy applies include/exclude and size
            p.pop("include", None)
            p.pop("exclude", None)
            p["size"] = _ALL_TERMS
        elif agg.type == "terms":
            p["size"] = int(p.get("size", 10)) + 1  # room for the null bucket
        body: dict[str, Any] = {agg.type: p}
        if agg.children:
            body["aggs"] = {c.name: self._tantivy(c, target) for c in agg.children}
        return body

    def _wants_all_keys(self, agg: Agg) -> bool:
        """Whether ParadeDB returns all keys of this terms aggregation."""
        return agg.type == "terms" and (
            id(agg) in self._all_keys
            or (self._filter_here and _filters_keys(agg, False))
        )

    def _widen_spans(self, aggs: list[Agg]) -> bool:
        """Widen range ``date_histogram`` spans to the years of the dates.

        Returns ``False`` if no span changes. Dates outside the default
        span leave a histogram incomplete; one statement finds the earliest
        start and latest end.
        """
        target = self.targets[0]
        fields = []
        for agg in aggs:
            spec = self._spec(target, agg.params["field"])
            assert spec is not None
            fields.append(spec.index_field)
        columns = ", ".join(
            f"pdb.agg({self.params.bind(json.dumps(body), 'jsonb')})"
            for field in fields
            for body in (
                {"min": {"field": f"{field}.gte"}},
                {"max": {"field": f"{field}.lte"}},
            )
        )
        try:
            row = self.conn.execute(
                text(
                    f"SAVEPOINT {_PUSHDOWN_SAVEPOINT}; "
                    f"SELECT {columns} FROM {target.table} AS t WHERE {target.where}"
                ),
                self.params.values,
            ).one()
        except DBAPIError as exc:
            log.debug("pdb.agg refused", error=str(exc.orig).splitlines()[0])
            self.conn.execute(text(f"ROLLBACK TO SAVEPOINT {_PUSHDOWN_SAVEPOINT}"))
            return False
        changed = False
        for i, agg in enumerate(aggs):
            low = (row[2 * i] or {}).get("value")
            high = (row[2 * i + 1] or {}).get("value")
            if low is None or high is None:
                continue
            try:
                # the bucket after the last edge must be a valid date too
                first = max(_from_pdb(low).year - 1, 1)
                last = min(_from_pdb(high).year + 2, 9998)
            except (OverflowError, OSError, ValueError):
                continue
            first = min(first, _RANGE_HISTOGRAM_SPAN[0])
            last = max(last, _RANGE_HISTOGRAM_SPAN[1])
            _, unit = self._interval(agg)
            per_year = {"year": 1, "quarter": 4, "month": 12}[unit]  # type: ignore[index]
            current = self._span(agg)
            wider = (min(first, current[0]), max(last, current[1]))
            if (wider[1] - wider[0]) * per_year <= _RANGE_HISTOGRAM_MAX_BUCKETS:
                first, last = wider  # also covers what earlier searches found
            if (first, last) == current or (
                (last - first) * per_year > _RANGE_HISTOGRAM_MAX_BUCKETS
            ):
                continue
            self._spans[agg.name] = (first, last)
            _KNOWN_SPANS[self._span_key(agg)] = (first, last)
            changed = True
        return changed

    def _span_key(self, agg: Agg) -> tuple[str, str, str]:
        _, unit = self._interval(agg)
        return (self.targets[0].table, agg.params["field"], str(unit))

    def _span(self, agg: Agg) -> tuple[int, int]:
        """The span (first, last year) of a range date histogram's buckets."""
        if agg.name in self._spans:
            return self._spans[agg.name]
        if len(self.targets) == 1:
            known = _KNOWN_SPANS.get(self._span_key(agg))
            if known is not None:
                return known
        return _RANGE_HISTOGRAM_SPAN

    def _push_down_safely(self, aggs: list[Agg]) -> tuple[dict[str, Any], list[Agg]]:
        """Push down ``aggs``; return the results and the aggregations refused.

        If ParadeDB refuses the statement, aggregations that filter keys are
        retried with the keys filtered here, then left to SQL, so that one
        aggregation doesn't send all of them to the (slower) SQL engine.
        """
        table = self.targets[0].table
        filtering = [a for a in aggs if _filters_keys(a)]
        attempts: list[tuple[list[Agg], bool]] = []
        if filtering and table not in _FILTER_KEYS_HERE:
            attempts.append((aggs, False))
        attempts.append((aggs, bool(filtering)))
        if filtering and len(filtering) < len(aggs):
            attempts.append(([a for a in aggs if a not in filtering], False))
        native_failed = False
        for chosen, filter_here in attempts:
            self._filter_here = filter_here
            try:
                result = self._push_down(chosen)
            except DBAPIError as exc:
                self._refusal = str(exc.orig).splitlines()[0]
                log.debug("pdb.agg refused", error=self._refusal)
                self.conn.execute(text(f"ROLLBACK TO SAVEPOINT {_PUSHDOWN_SAVEPOINT}"))
                native_failed = native_failed or (bool(filtering) and not filter_here)
                continue
            finally:
                self._filter_here = False
            if filter_here and native_failed:
                _FILTER_KEYS_HERE.add(table)
            return result, [a for a in aggs if a not in chosen]
        return {}, aggs

    def _push_down(self, aggs: list[Agg]) -> dict[str, Any]:
        target = self.targets[0]
        bodies = [self._tantivy_bodies(a, target) for a in aggs]
        columns = ", ".join(
            f"pdb.agg({self.params.bind(json.dumps(body), 'jsonb')})"
            for agg_bodies in bodies
            for body in agg_bodies
        )
        # The savepoint, for a fallback to SQL if ParadeDB refuses, is set in
        # the same round trip; it needs no release before the commit.
        row = self.conn.execute(
            text(
                f"SAVEPOINT {_PUSHDOWN_SAVEPOINT}; "
                f"SELECT {columns} FROM {target.table} AS t WHERE {target.where}"
            ),
            self.params.values,
        ).one()
        values = list(row)
        # Documents without the field form a null bucket, ranked like any
        # other: cut off by ``size``, they are counted in sum_other_doc_count.
        # Ask for all keys of those aggregations, to count the others here.
        offsets = itertools.accumulate((len(b) for b in bodies), initial=0)
        cut = [
            (i, offset)
            for i, (agg, offset) in enumerate(zip(aggs, offsets, strict=False))
            if agg.type != "date_histogram" and _null_cut_off(agg, values[offset])
        ]
        if cut:
            for i, _ in cut:
                self._all_keys.update(_terms_ids(aggs[i]))
            again = self.conn.execute(
                text(
                    "SELECT "
                    + ", ".join(
                        "pdb.agg("
                        + self.params.bind(
                            json.dumps(self._tantivy(aggs[i], target)), "jsonb"
                        )
                        + ")"
                        for i, _ in cut
                    )
                    + f" FROM {target.table} AS t WHERE {target.where}"
                ),
                self.params.values,
            ).one()
            for (_, offset), value in zip(cut, again, strict=True):
                values[offset] = value
        values_iter = iter(values)
        result = {}
        for agg, agg_bodies in zip(aggs, bodies, strict=True):
            if agg.type == "date_histogram":
                parts = [next(values_iter) for _ in agg_bodies]
                result[agg.name] = self._range_histogram(agg, target, parts)
            else:
                value = next(values_iter)
                try:
                    result[agg.name] = self._fix_tantivy(agg, target, value)
                except _Incomplete:
                    result[agg.name] = _INCOMPLETE
        return result

    def _tantivy_bodies(self, agg: Agg, target: AggTarget) -> list[dict[str, Any]]:
        """The ``pdb.agg`` bodies of an aggregation (one column each)."""
        if agg.type != "date_histogram":
            return [self._tantivy(agg, target)]
        # A date_histogram on a date_range field: range starts and ends per
        # bucket, and the documents whose ranges can't be paired.
        spec = self._spec(target, agg.params["field"])
        assert spec is not None
        ranges = [
            {
                **({"from": _to_pdb(low)} if low is not None else {}),
                **({"to": _to_pdb(high)} if high is not None else {}),
            }
            for low, high in self._range_boundaries(agg)
        ]
        field = spec.index_field
        return [
            {"range": {"field": f"{field}.gte", "ranges": ranges}},
            {"range": {"field": f"{field}.lte", "ranges": ranges}},
            {"value_count": {"field": f"{field}.{RANGE_IRREGULAR}"}},
        ]

    def _range_boundaries(
        self, agg: Agg
    ) -> list[tuple[datetime | None, datetime | None]]:
        """Bucket intervals over the supported span, plus open ends."""
        _, unit = self._interval(agg)
        zone = parse_time_zone(agg.params.get("time_zone"))
        first, last = self._span(agg)
        sign, amount, u = _STEP[unit]  # type: ignore[index]
        edges = []
        k = datetime(first, 1, 1, tzinfo=zone)
        end = datetime(last, 1, 1, tzinfo=zone)
        while k <= end:
            edges.append(k.astimezone(UTC))
            k = _apply(k, sign, amount, u)
        return [
            (None, edges[0]),
            *zip(edges, edges[1:], strict=False),
            (edges[-1], None),
        ]

    def _fix_tantivy(self, agg: Agg, target: AggTarget, value: dict[str, Any]) -> dict:
        """Turn a Tantivy result into OpenSearch's format."""
        if value is None:
            # pdb.agg returns NULL (not an empty result) for an empty table
            return self._empty(agg)
        spec = self._spec(target, agg.params["field"])
        assert spec is not None
        if agg.type == "date_histogram":
            return self._range_histogram(agg, spec, value)
        if agg.type == "terms":
            size = int(agg.params.get("size", 10))
            buckets = [b for b in value.get("buckets", []) if b.get("key") is not None]
            other = int(value.get("sum_other_doc_count", 0))
            if self._wants_all_keys(agg):
                if other:
                    raise _Incomplete  # more keys than _ALL_TERMS
                p = agg.params
                buckets = [
                    b
                    for b in buckets
                    if _included(b["key"], p.get("include"), p.get("exclude"))
                ]
            other += sum(b["doc_count"] for b in buckets[size:])
            fixed = []
            for bucket in buckets[:size]:
                out = {"key": bucket["key"], "doc_count": bucket["doc_count"]}
                if "key_as_string" in bucket:
                    out["key_as_string"] = bucket["key_as_string"]
                for child in agg.children:
                    out[child.name] = self._fix_tantivy(
                        child, target, bucket.get(child.name)
                    )
                fixed.append(out)
            return {
                "doc_count_error_upper_bound": 0,
                "sum_other_doc_count": other,
                "buckets": fixed,
            }
        if agg.type == "range":
            found = {(b.get("from"), b.get("to")): b for b in value.get("buckets", [])}
            fixed = []
            for r in agg.params.get("ranges", []):
                low = None if r.get("from") is None else float(r["from"])
                high = None if r.get("to") is None else float(r["to"])
                bucket = found.get((low, high), {})
                out = {"key": r.get("key", _range_key(low, high))}
                if low is not None:
                    out["from"] = low
                if high is not None:
                    out["to"] = high
                out["doc_count"] = bucket.get("doc_count", 0)
                for child in agg.children:
                    out[child.name] = (
                        self._fix_tantivy(child, target, bucket.get(child.name))
                        if child.name in bucket
                        else self._empty(child)
                    )
                fixed.append(out)
            return {"buckets": fixed}
        if agg.type == "histogram":
            fixed = []
            for bucket in value.get("buckets", []):
                out = {
                    k: v
                    for k, v in bucket.items()
                    if k in ("key", "from", "to", "doc_count")
                }
                for child in agg.children:
                    out[child.name] = self._fix_tantivy(
                        child, target, bucket.get(child.name)
                    )
                fixed.append(out)
            return {"buckets": fixed}
        if agg.type in ("min", "max") and spec.kind is Kind.DATE:
            raw = value.get("value")
            if raw is None:
                return {"value": None}
            return _date_value(_from_pdb(raw), _java_format(agg.params.get("format")))
        if agg.type in ("cardinality", "value_count"):
            return {"value": int(value.get("value") or 0)}
        if agg.type == "stats":
            count = int(value.get("count", 0))
            return {
                "count": count,
                "min": value.get("min") if count else None,
                "max": value.get("max") if count else None,
                "avg": value.get("avg") if count else None,
                "sum": value.get("sum") or 0.0,
            }
        if agg.type == "sum":
            return {"value": float(value.get("value") or 0.0)}
        return {"value": value.get("value")}

    def _range_histogram(
        self, agg: Agg, target: AggTarget, values: list[dict[str, Any] | None]
    ) -> Any:
        """Buckets of a range ``date_histogram`` from start and end counts.

        A range overlaps bucket ``[b, next)`` if it starts before ``next``
        and does not end before ``b``, so the bucket's count is the number of
        ranges starting before ``next`` minus those ending before ``b``,
        counting each document once, as :meth:`_range_field_keys` does. This
        holds for one closed range per document (``gte <= lte`` is checked
        at indexing); other documents, and dates outside the span, leave the
        evaluation to SQL (:data:`_INCOMPLETE`).
        """
        starts_agg, ends_agg, irregular = values
        if starts_agg is None or ends_agg is None:
            return self._empty(agg)  # empty table
        boundaries = self._range_boundaries(agg)
        # by bounds, not position: some ParadeDB versions add buckets ("*-*")
        wanted = [
            (
                None if low is None else float(_to_pdb(low)),
                None if high is None else float(_to_pdb(high)),
            )
            for low, high in boundaries
        ]
        starts = _range_counts(starts_agg, wanted)
        ends = _range_counts(ends_agg, wanted)
        if (
            starts is None
            or ends is None
            or int((irregular or {}).get("value") or 0)
            or starts[0]
            or starts[-1]
            or ends[0]
            or ends[-1]
            or sum(starts) != sum(ends)
        ):
            return _INCOMPLETE
        buckets: list[tuple[datetime, int]] = []
        started = ended = 0  # ranges starting before next, ending before b
        for i in range(1, len(boundaries) - 1):
            started += starts[i]
            count = started - ended
            ended += ends[i]
            if count:
                buckets.append((boundaries[i][0], count))  # type: ignore[arg-type]
        spec = self._spec(target, agg.params["field"])
        kept = self._select_buckets(agg, {(): buckets} if buckets else {})
        return self._bucket_response(agg, spec, kept[()], (), {}, buckets)

    # -- SQL engine: materialisation ----------------------------------------

    def _tmp_name(self, prefix: str) -> str:
        self._tmp += 1
        return f"_agg{prefix}{self._tmp}"

    def _value_column(self, name: str, part: str = "") -> str:
        key = (name, part)
        if key not in self._values:
            self._values[key] = f"v{len(self._values)}"
        if self._used is not None:
            self._used.add(self._values[key])
        return self._values[key]

    def _collect(self, aggs: list[Agg]) -> None:
        """Register the value columns and filters the aggregations need."""
        for agg in aggs:
            p = agg.params
            if agg.type in ("filter", "filters"):
                pass
            elif agg.type == "top_hits":
                for key in _sort_fields(p.get("sort")):
                    if key == "_score":
                        self._need_score = True
                    else:
                        self._value_column(key)
                if not p.get("sort"):
                    self._need_score = True
            elif agg.type not in ("nested", "reverse_nested") and "field" in p:
                spec = self._field_spec(p["field"])
                if spec is not None and spec.kind is Kind.RANGE:
                    self._value_column(p["field"], "gte")
                    self._value_column(p["field"], "lte")
                else:
                    self._value_column(p["field"])
            elif agg.type not in ("nested", "reverse_nested") and "script" in p:
                raise UnsupportedQueryError("script aggregations are not supported")
            self._collect(agg.children)

    def _matched_sql(self) -> str:
        """The matched documents with the registered value columns."""
        selects = []
        for target in self.targets:
            columns = [f"{target.ordinal} AS _ord", "t.id"]
            for (name, part), column in self._values.items():
                spec = target.layout.fields.get(name)
                if spec is None or spec.kind in (Kind.IGNORED, Kind.TEXT):
                    columns.append(f"NULL::jsonb AS {column}")
                    continue
                path = f"{spec.path}.{part}" if part else spec.path
                columns.append(
                    f't."{spec.column}" -> {self.params.bind(path)} AS {column}'
                )
            if self._need_score:
                columns.append("pdb.score(t.id) AS _score")
            selects.append(
                f"SELECT {', '.join(columns)} FROM {target.table} AS t "
                f"WHERE {target.where}"
            )
        return " UNION ALL ".join(f"({s})" for s in selects)

    def _materialise(self) -> None:
        self.conn.execute(
            text(
                "CREATE TEMP TABLE _aggm ON COMMIT DROP AS SELECT "
                f"row_number() OVER () AS rid, s.* FROM ({self._matched_sql()}) AS s"
            ),
            self.params.values,
        )

    def _evaluate_direct(self, aggs: list[Agg]) -> dict[str, Any]:
        """Bucket aggregations without sub-aggregations, in one statement.

        Each aggregation's buckets are counted with a ``GROUP BY`` over the
        matched documents, without the temporary tables of nested evaluation:
        one round trip for all of them.
        """
        keys, used = [], []
        for agg in aggs:
            self._used = set()
            keys.append(self._keys_sql(agg))
            used.append(sorted(self._used))
            self._used = None
        types = sorted({key_type for _, key_type in keys})
        parts = []
        for i, ((keys_sql, key_type), cols) in enumerate(zip(keys, used, strict=True)):
            # one key column per SQL type, NULL in the other aggregations' rows
            columns = ", ".join(
                f"kk.k::{t} AS k_{t}" if t == key_type else f"NULL::{t} AS k_{t}"
                for t in types
            )
            # Documents with the same values have the same keys: expand each
            # distinct combination once (e.g. a publication date range into
            # years) and weight it by its number of documents.
            group = f" GROUP BY {', '.join(cols)}" if cols else ""
            distinct = (
                f"(SELECT {''.join(c + ', ' for c in cols)}count(*) AS c FROM m{group})"
            )
            parts.append(
                f"(SELECT {i} AS a, {columns}, sum(m.c)::bigint AS n "
                f"FROM {distinct} AS m CROSS JOIN LATERAL {keys_sql} AS kk "
                "GROUP BY kk.k)"
            )
        rows = self.conn.execute(
            text(
                f"WITH m AS MATERIALIZED ({self._matched_sql()}) "
                + " UNION ALL ".join(parts)
            ),
            self.params.values,
        ).all()
        counts: list[list[tuple[Any, int]]] = [[] for _ in aggs]
        for row in rows:
            key = getattr(row, f"k_{keys[row.a][1]}")
            counts[row.a].append((key, row.n))
        result = {}
        for agg, buckets in zip(aggs, counts, strict=True):
            by_parent = {(): buckets} if buckets else {}
            kept = self._select_buckets(agg, by_parent)
            spec = self._field_spec(agg.params.get("field", ""))
            result[agg.name] = self._bucket_response(
                agg, spec, kept[()], (), {}, buckets
            )
        return result

    def _filter_table(self, query: dict[str, Any]) -> str:
        """Temp table of the rows (``rid``) that also match ``query``."""
        name = self._tmp_name("f")
        selects = [
            f"SELECT {t.ordinal} AS _ord, t.id FROM {t.table} AS t "
            f"WHERE {t.where} AND {t.compile_filter(query)}"
            for t in self.targets
        ]
        union = " UNION ALL ".join(f"({s})" for s in selects)
        self.conn.execute(
            text(
                f"CREATE TEMP TABLE {name} ON COMMIT DROP AS SELECT m.rid FROM _aggm m "
                f"JOIN ({union}) AS f ON f._ord = m._ord AND f.id = m.id"
            ),
            self.params.values,
        )
        return name

    # -- SQL engine: evaluation ----------------------------------------------

    def _values_sql(self, column: str) -> str:
        v = f"m.{column}"
        return (
            f"jsonb_array_elements(CASE jsonb_typeof({v}) WHEN 'array' THEN {v} "
            f"ELSE jsonb_build_array({v}) END)"
        )

    def _typed(self, spec: FieldSpec | None, x: str = "x") -> str:
        raw = f"({x} #>> '{{}}')"
        if spec is None:
            return raw
        match spec.kind:
            case Kind.NUMBER:
                return f"{raw}::numeric"
            case Kind.DATE:
                return f"{raw}::timestamptz"
            case Kind.BOOLEAN:
                return f"{raw}::boolean::int"
            case Kind.KEYWORD if spec.tokenizer.kind == "literal_normalized":
                if dict(spec.tokenizer.options).get("lowercase", "true") != "false":
                    return f"lower({raw})"
        return raw

    def _evaluate(
        self, agg: Agg, parent: str, groups: list[str]
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        """Evaluate ``agg`` per parent bucket.

        :param parent: Table/subquery with ``rid`` and the parent key columns.
        :param groups: Names of the parent key columns.
        :returns: Result per tuple of parent keys.
        """
        if agg.type in METRIC_TYPES:
            return self._metric(agg, parent, groups)
        return self._bucket(agg, parent, groups)

    def _keys_sql(self, agg: Agg) -> tuple[str, str]:
        """``(key set subquery, SQL key type)`` for a bucket aggregation."""
        p = agg.params
        if agg.type in ("nested", "reverse_nested"):
            return "(SELECT 1 AS k)", "int"
        if agg.type == "filter":
            table = self._filter_table(p)
            return f"(SELECT 1 AS k WHERE m.rid IN (SELECT rid FROM {table}))", "int"
        if agg.type == "filters":
            filters = p.get("filters", {})
            items = filters.items() if isinstance(filters, dict) else enumerate(filters)
            parts = []
            for key, query in items:
                table = self._filter_table(query)
                parts.append(
                    f"SELECT {self.params.bind(str(key), 'text')} AS k "
                    f"WHERE m.rid IN (SELECT rid FROM {table})"
                )
            return "(" + " UNION ALL ".join(parts) + ")", "text"
        name = p.get("field", "")
        spec = self._field_spec(name)
        if spec is None:
            if agg.type == "missing":
                return "(SELECT 1 AS k)", "int"
            return "(SELECT NULL::text AS k WHERE FALSE)", "text"
        if agg.type == "missing":
            col = self._value_column(name)
            values = self._values_sql(col)
            return (
                f"(SELECT 1 AS k WHERE NOT EXISTS (SELECT 1 FROM {values} "
                f"AS v(x) WHERE {_HAS}))",
                "int",
            )
        if spec.kind is Kind.RANGE:
            return self._range_field_keys(agg, spec), "timestamptz"
        col = self._value_column(name)
        typed = self._typed(spec)
        values = f"{self._values_sql(col)} AS v(x)"
        match agg.type:
            case "terms":
                keys = f"(SELECT DISTINCT {typed} AS k FROM {values} WHERE {_HAS})"
                if p.get("missing") is not None:
                    missing = self.params.bind(
                        _to_key(spec, p["missing"]), _sql_type(spec)
                    )
                    keys = (
                        f"(SELECT k FROM {keys} AS kk UNION ALL SELECT {missing} "
                        f"WHERE NOT EXISTS (SELECT 1 FROM {values} WHERE {_HAS}))"
                    )
                return keys, _sql_type(spec)
            case "histogram":
                interval = self.params.bind(str(p["interval"]), "numeric")
                offset = self.params.bind(str(p.get("offset", 0)), "numeric")
                return (
                    f"(SELECT DISTINCT floor(({typed} - {offset}) / {interval}) * "
                    f"{interval} + {offset} AS k FROM {values} WHERE {_HAS})",
                    "numeric",
                )
            case "date_histogram":
                bucket = self._date_bucket(agg, typed)
                return (
                    f"(SELECT DISTINCT {bucket} AS k FROM {values} WHERE {_HAS})",
                    "timestamptz",
                )
            case "range" | "date_range":
                ranges = self._ranges(agg, spec)
                parts = []
                for i, (low, high) in enumerate(ranges):
                    conds = []
                    if low is not None:
                        conds.append(
                            f"{typed} >= {self.params.bind(low, _sql_type(spec))}"
                        )
                    if high is not None:
                        conds.append(
                            f"{typed} < {self.params.bind(high, _sql_type(spec))}"
                        )
                    parts.append(
                        f"SELECT {i} AS k WHERE EXISTS (SELECT 1 FROM {values} "
                        f"WHERE {_HAS} AND {' AND '.join(conds) or 'TRUE'})"
                    )
                if not parts:
                    return "(SELECT NULL::int AS k WHERE FALSE)", "int"
                return "(" + " UNION ALL ".join(parts) + ")", "int"
        raise UnsupportedQueryError(f"aggregation [{agg.type}] is not supported")

    def _interval(self, agg: Agg) -> tuple[str, str | float]:
        """``("calendar", unit)`` or ``("fixed", seconds)``."""
        p = agg.params
        value = (
            p.get("calendar_interval") or p.get("fixed_interval") or p.get("interval")
        )
        if value is None:
            raise UnsupportedQueryError("date_histogram needs an interval")
        if value in _CALENDAR and not p.get("fixed_interval"):
            return "calendar", _CALENDAR[value]
        m = _FIXED.match(str(value))
        if not m:
            raise UnsupportedQueryError(f"unsupported interval [{value}]")
        return "fixed", int(m[1]) * _FIXED_SECONDS[m[2]]

    def _date_bucket(self, agg: Agg, ts: str) -> str:
        kind, unit = self._interval(agg)
        tz = self._tz_sql(agg.params.get("time_zone"))
        if kind == "calendar":
            u = self.params.bind(unit, "text")
            return f"(date_trunc({u}, {ts} AT TIME ZONE {tz}) AT TIME ZONE {tz})"
        secs = self.params.bind(float(unit), "double precision")
        return f"to_timestamp(floor(extract(epoch FROM {ts}) / {secs}) * {secs})"

    def _tz_sql(self, value: str | None) -> str:
        """A time zone for ``AT TIME ZONE``; offsets become intervals.

        PostgreSQL reads a text offset like ``+02:00`` as a POSIX zone, with
        the sign inverted; an interval has the ISO meaning.
        """
        name = _tz_name(value)
        if re.fullmatch(r"[+-]\d{2}:?\d{2}", name):
            iso = name if ":" in name else f"{name[:3]}:{name[3:]}"
            return self.params.bind(iso, "interval")
        return self.params.bind(name, "text")

    def _bounds(self, agg: Agg, key: str) -> tuple[datetime | None, datetime | None]:
        bounds = agg.params.get(key) or {}
        tz = agg.params.get("time_zone")
        fmt = agg.params.get("format")
        low = bounds.get("min")
        high = bounds.get("max")
        return (
            (
                resolve(low, self.now, False, tz, _date_fmt(fmt))
                if low is not None
                else None
            ),
            (
                resolve(high, self.now, True, tz, _date_fmt(fmt))
                if high is not None
                else None
            ),
        )

    def _range_field_keys(self, agg: Agg, spec: FieldSpec) -> str:
        """Buckets of a ``date_histogram`` on a ``date_range`` field.

        A document counts in every bucket its range overlaps; open ends are
        closed with ``hard_bounds``/``extended_bounds``.
        """
        if agg.type != "date_histogram":
            raise UnsupportedQueryError(f"[{agg.type}] on range field [{spec.path}]")
        lo = f"(m.{self._value_column(spec.path, 'gte')} #>> '{{}}')::timestamptz"
        hi = f"(m.{self._value_column(spec.path, 'lte')} #>> '{{}}')::timestamptz"
        has_bound = f"({lo} IS NOT NULL OR {hi} IS NOT NULL)"
        hard_lo, hard_hi = self._bounds(agg, "hard_bounds")
        ext_lo, ext_hi = self._bounds(agg, "extended_bounds")
        fallback_lo = hard_lo or ext_lo
        fallback_hi = hard_hi or ext_hi
        start = f"COALESCE({lo}, {self.params.bind(fallback_lo, 'timestamptz')}, {hi})"
        end = f"COALESCE({hi}, {self.params.bind(fallback_hi, 'timestamptz')}, {lo})"
        if hard_lo is not None:
            start = f"GREATEST({start}, {self.params.bind(hard_lo, 'timestamptz')})"
        if hard_hi is not None:
            end = f"LEAST({end}, {self.params.bind(hard_hi, 'timestamptz')})"
        kind, unit = self._interval(agg)
        tz = self._tz_sql(agg.params.get("time_zone"))
        if kind == "calendar":
            u = self.params.bind(unit, "text")
            step = self.params.bind(
                f"1 {unit}" if unit != "quarter" else "3 month", "interval"
            )
            first = f"date_trunc({u}, {start} AT TIME ZONE {tz})"
            last = f"date_trunc({u}, {end} AT TIME ZONE {tz})"
            return (
                f"(SELECT g AT TIME ZONE {tz} AS k FROM "
                f"generate_series({first}, {last}, {step}) AS g "
                f"WHERE {start} <= {end} AND {has_bound})"
            )
        secs = self.params.bind(str(unit), "numeric")
        return (
            f"(SELECT to_timestamp(g::double precision) AS k FROM generate_series("
            f"floor(extract(epoch FROM {start})::numeric / {secs}) * {secs}, "
            f"floor(extract(epoch FROM {end})::numeric / {secs}) * {secs}, "
            f"{secs}) AS g "
            f"WHERE {start} <= {end} AND {has_bound})"
        )

    def _ranges(self, agg: Agg, spec: FieldSpec) -> list[tuple[Any, Any]]:
        result = []
        for r in agg.params.get("ranges", []):
            low, high = r.get("from"), r.get("to")
            if spec.kind is Kind.DATE:
                tz, fmt = agg.params.get("time_zone"), agg.params.get("format")
                low = (
                    resolve(low, self.now, False, tz, _date_fmt(fmt))
                    if low is not None
                    else None
                )
                high = (
                    resolve(high, self.now, False, tz, _date_fmt(fmt))
                    if high is not None
                    else None
                )
            else:
                low = None if low is None else str(low)
                high = None if high is None else str(high)
            result.append((low, high))
        return result

    def _bucket(
        self, agg: Agg, parent: str, groups: list[str]
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        keys_sql, key_type = self._keys_sql(agg)
        level = f"g{len(groups)}"
        name = self._tmp_name("r")
        group_cols = "".join(f"p.{g}, " for g in groups)
        self.conn.execute(
            text(
                f"CREATE TEMP TABLE {name} ON COMMIT DROP AS SELECT p.rid, {group_cols}"
                f"kk.k::{key_type} AS {level} FROM {parent} AS p JOIN _aggm m "
                f"ON m.rid = p.rid CROSS JOIN LATERAL {keys_sql} AS kk"
            ),
            self.params.values,
        )
        all_groups = [*groups, level]
        gl = ", ".join(all_groups)
        counts = self.conn.execute(
            text(f"SELECT {gl}, count(*) AS doc_count FROM {name} GROUP BY {gl}")
        ).all()
        by_parent: dict[tuple, list[tuple[Any, int]]] = defaultdict(list)
        for row in counts:
            by_parent[tuple(row[: len(groups)])].append((row[len(groups)], row[-1]))

        kept = self._select_buckets(agg, by_parent)
        child_parent = name
        if agg.type == "terms":
            kept_table = self._tmp_name("k")
            columns = ", ".join(f"{g} text" for g in all_groups)
            self.conn.execute(
                text(f"CREATE TEMP TABLE {kept_table} ({columns}) ON COMMIT DROP")
            )
            rows = [
                {
                    f"c{i}": None if v is None else str(v)
                    for i, v in enumerate((*pk, key))
                }
                for pk, buckets in kept.items()
                for key, _ in buckets
            ]
            if rows:
                # one statement (not one round trip per key)
                arrays = ", ".join(
                    f"CAST(:c{i} AS text[])" for i in range(len(all_groups))
                )
                self.conn.execute(
                    text(f"INSERT INTO {kept_table} SELECT * FROM unnest({arrays})"),
                    {
                        f"c{i}": [row[f"c{i}"] for row in rows]
                        for i in range(len(all_groups))
                    },
                )
            join = " AND ".join(
                f"r.{g}::text IS NOT DISTINCT FROM k.{g}" for g in all_groups
            )
            child_parent = f"(SELECT r.* FROM {name} r JOIN {kept_table} k ON {join})"

        children = {
            c.name: self._evaluate(c, child_parent, all_groups) for c in agg.children
        }
        spec = (
            self._field_spec(agg.params.get("field", ""))
            if "field" in agg.params
            else None
        )
        return {
            pk: self._bucket_response(
                agg, spec, buckets, pk, children, by_parent.get(pk, [])
            )
            for pk, buckets in kept.items()
        }

    def _select_buckets(
        self, agg: Agg, by_parent: dict[tuple, list[tuple[Any, int]]]
    ) -> dict[tuple, list[tuple[Any, int]]]:
        """Order, filter, limit and fill the buckets of each parent."""
        p = agg.params
        result: dict[tuple, list[tuple[Any, int]]] = {}
        parents = by_parent or {(): []}
        for pk, buckets in parents.items():
            if agg.type == "terms":
                include, exclude = p.get("include"), p.get("exclude")
                buckets = [b for b in buckets if _included(b[0], include, exclude)]
                buckets = [b for b in buckets if b[1] >= int(p.get("min_doc_count", 1))]
                buckets.sort(key=_terms_order(p.get("order")))
                buckets = buckets[: int(p.get("size", 10))]
            elif agg.type in ("date_histogram", "histogram"):
                buckets = self._fill_histogram(agg, buckets)
            elif agg.type in ("range", "date_range"):
                counts = dict(buckets)
                buckets = [
                    (i, counts.get(i, 0)) for i in range(len(p.get("ranges", [])))
                ]
            elif agg.type == "filters":
                counts = dict(buckets)
                filters = p.get("filters", {})
                keys = (
                    list(filters)
                    if isinstance(filters, dict)
                    else [str(i) for i in range(len(filters))]
                )
                buckets = [(k, counts.get(k, 0)) for k in keys]
            else:  # single-bucket aggregations
                buckets = [(1, dict(buckets).get(1, 0))]
            result[pk] = buckets
        return result

    def _fill_histogram(
        self, agg: Agg, buckets: list[tuple[Any, int]]
    ) -> list[tuple[Any, int]]:
        p = agg.params
        min_count = int(p.get("min_doc_count", 0))
        buckets = sorted(buckets, key=lambda b: b[0])
        if agg.type == "date_histogram":
            hard_lo, hard_hi = self._bounds(agg, "hard_bounds")
            buckets = [
                b
                for b in buckets
                if (hard_lo is None or b[0] >= _trunc_floor(self, agg, hard_lo))
                and (hard_hi is None or b[0] <= hard_hi)
            ]
        if min_count > 0:
            result = [b for b in buckets if b[1] >= min_count]
        else:
            result = self._gaps(agg, buckets)
        if isinstance(p.get("order"), dict) and p["order"].get("_key") == "desc":
            result.reverse()
        elif isinstance(p.get("order"), dict) and "_count" in p["order"]:
            result.sort(key=lambda b: b[1], reverse=p["order"]["_count"] == "desc")
        return result

    def _gaps(self, agg: Agg, buckets: list[tuple[Any, int]]) -> list[tuple[Any, int]]:
        """Insert empty buckets between the first and last (and extended) keys."""
        keys = [b[0] for b in buckets]
        counts = dict(buckets)
        if agg.type == "histogram":
            interval = Decimal(str(agg.params["interval"]))
            ext = agg.params.get("extended_bounds") or {}
            if ext:
                lo = (
                    Decimal(str(ext.get("min", keys[0] if keys else 0))) // interval
                ) * interval
                hi = (
                    Decimal(str(ext.get("max", keys[-1] if keys else 0))) // interval
                ) * interval
                keys = [*keys, lo, hi]
            if not keys:
                return []
            start, end = min(keys), max(keys)
            result, k = [], start
            while k <= end and len(result) < 100000:
                result.append((k, counts.get(k, 0)))
                k += interval
            return result
        ext_lo, ext_hi = self._bounds(agg, "extended_bounds")
        hard_lo, hard_hi = self._bounds(agg, "hard_bounds")
        if ext_lo is not None:
            keys.append(
                _trunc_floor(self, agg, max(ext_lo, hard_lo) if hard_lo else ext_lo)
            )
        if ext_hi is not None:
            keys.append(
                _trunc_floor(self, agg, min(ext_hi, hard_hi) if hard_hi else ext_hi)
            )
        if not keys:
            return []
        start, end = min(keys), max(keys)
        kind, unit = self._interval(agg)
        zone = parse_time_zone(agg.params.get("time_zone"))
        result, k = [], start.astimezone(zone)
        while k <= end and len(result) < 100000:
            result.append(
                (k.astimezone(UTC), counts.get(k.astimezone(UTC), counts.get(k, 0)))
            )
            try:
                if kind == "calendar":
                    sign, amount, u = _STEP[unit]  # type: ignore[index]
                    k = _apply(k, sign, amount, u)
                else:
                    k = k + timedelta(seconds=float(unit))
            except (OverflowError, ValueError):
                break  # past the year 9999
        return result

    def _bucket_response(
        self,
        agg: Agg,
        spec: FieldSpec | None,
        buckets: list[tuple[Any, int]],
        pk: tuple,
        children: dict[str, dict[tuple, dict[str, Any]]],
        all_buckets: list[tuple[Any, int]],
    ) -> dict[str, Any]:
        p = agg.params
        fmt = _java_format(p.get("format"))
        zone = parse_time_zone(p.get("time_zone"))

        def sub(key: Any) -> dict[str, Any]:
            out = {}
            for child in agg.children:
                results = children[child.name]
                out[child.name] = results.get((*pk, key), self._empty(child))
                if child.meta:
                    out[child.name]["meta"] = child.meta
            return out

        def key_lookup(key: Any) -> Any:
            # child results are keyed by the raw SQL key
            return key

        if agg.type in ("filter", "missing", "nested", "reverse_nested"):
            ((key, count),) = buckets
            return {"doc_count": count, **sub(key_lookup(key))}
        if agg.type == "filters":
            items = {k: {"doc_count": c, **sub(k)} for k, c in buckets}
            if isinstance(p.get("filters"), list):
                return {"buckets": list(items.values())}
            return {"buckets": items}
        if agg.type in ("range", "date_range"):
            ranges = p.get("ranges", [])
            out_buckets = []
            for i, count in buckets:
                r = ranges[i]
                bucket: dict[str, Any] = {}
                low, high = (
                    self._ranges(agg, spec)[i] if spec else (r.get("from"), r.get("to"))
                )
                if agg.type == "date_range" or (spec and spec.kind is Kind.DATE):
                    fl = fmt(low.astimezone(zone)) if low else "*"
                    fh = fmt(high.astimezone(zone)) if high else "*"
                    bucket["key"] = r.get("key", f"{fl}-{fh}")
                    if low:
                        bucket["from"], bucket["from_as_string"] = (
                            float(_epoch_ms(low)),
                            fl,
                        )
                    if high:
                        bucket["to"], bucket["to_as_string"] = (
                            float(_epoch_ms(high)),
                            fh,
                        )
                else:
                    lo = None if r.get("from") is None else float(r["from"])
                    hi = None if r.get("to") is None else float(r["to"])
                    bucket["key"] = r.get("key", _range_key(lo, hi))
                    if lo is not None:
                        bucket["from"] = lo
                    if hi is not None:
                        bucket["to"] = hi
                bucket["doc_count"] = count
                bucket.update(sub(i))
                out_buckets.append(bucket)
            if p.get("keyed"):
                return {"buckets": {b.pop("key"): b for b in out_buckets}}
            return {"buckets": out_buckets}
        out = []
        for key, count in buckets:
            bucket = {**_format_key(spec, key, fmt, zone, agg.type), "doc_count": count}
            bucket.update(sub(key))
            out.append(bucket)
        if agg.type == "terms":
            shown = sum(c for _, c in buckets)
            total = sum(
                c
                for k, c in all_buckets
                if _included(k, p.get("include"), p.get("exclude"))
            )
            return {
                "doc_count_error_upper_bound": 0,
                "sum_other_doc_count": max(total - shown, 0),
                "buckets": out,
            }
        return {"buckets": out}

    # -- metrics -------------------------------------------------------------

    def _metric(
        self, agg: Agg, parent: str, groups: list[str]
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        if agg.type == "top_hits":
            return self._top_hits(agg, parent, groups)
        p = agg.params
        spec = self._field_spec(p.get("field", ""))
        gl = ", ".join(f"p.{g}" for g in groups)
        select_groups = f"{gl}, " if groups else ""
        group_by = f" GROUP BY {gl}" if groups else ""
        if spec is None:
            rows = self.conn.execute(
                text(f"SELECT {select_groups}count(*) FROM {parent} AS p{group_by}")
            ).all()
            return {tuple(r[: len(groups)]): self._empty(agg) for r in rows}
        col = self._value_column(p["field"])
        typed = self._typed(spec)
        values = f"LEFT JOIN LATERAL {self._values_sql(col)} AS v(x) ON {_HAS}"
        exprs = {
            "sum": f"COALESCE(sum({typed}), 0)",
            "avg": f"avg({typed})",
            "min": f"min({typed})",
            "max": f"max({typed})",
            "value_count": f"count({typed})",
            "cardinality": f"count(DISTINCT {typed})",
            "stats": f"count({typed}), min({typed}), max({typed}), avg({typed}), "
            f"COALESCE(sum({typed}), 0)",
        }
        if agg.type == "percentiles":
            percents = p.get("percents", [1, 5, 25, 50, 75, 95, 99])
            array = self.params.bind(
                [float(x) / 100 for x in percents], "double precision[]"
            )
            expr = f"percentile_cont({array}) WITHIN GROUP (ORDER BY {typed})"
        else:
            expr = exprs[agg.type]
        rows = self.conn.execute(
            text(
                f"SELECT {select_groups}{expr} FROM {parent} AS p JOIN _aggm m "
                f"ON m.rid = p.rid {values}{group_by}"
            ),
            self.params.values,
        ).all()
        fmt = _java_format(p.get("format"))
        result = {}
        for row in rows:
            pk, vals = tuple(row[: len(groups)]), row[len(groups) :]
            result[pk] = self._metric_response(agg, spec, vals, fmt)
        return result

    def _metric_response(self, agg: Agg, spec: FieldSpec, vals: Any, fmt: Any) -> dict:
        if agg.type == "stats":
            count, low, high, avg, total = vals
            return {
                "count": count,
                "min": _float(low),
                "max": _float(high),
                "avg": _float(avg),
                "sum": float(total or 0),
            }
        if agg.type == "percentiles":
            percents = agg.params.get("percents", [1, 5, 25, 50, 75, 95, 99])
            values = vals[0] or [None] * len(percents)
            return {
                "values": {
                    str(float(k)): _float(v)
                    for k, v in zip(percents, values, strict=True)
                }
            }
        (value,) = vals
        if agg.type in ("min", "max") and isinstance(value, datetime):
            return _date_value(value, fmt)
        if agg.type in ("value_count", "cardinality"):
            return {"value": int(value or 0)}
        if agg.type == "sum":
            return {"value": float(value or 0)}
        return {"value": _float(value)}

    def _top_hits(
        self, agg: Agg, parent: str, groups: list[str]
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        p = agg.params
        size, offset = int(p.get("size", 3)), int(p.get("from", 0))
        orders = []
        for key, desc in _sort_keys(p.get("sort")):
            if key == "_score":
                orders.append(f"m._score {'DESC' if desc else 'ASC'}")
                continue
            spec = self._field_spec(key)
            if spec is None:
                continue
            col = self._value_column(key)
            agg_fn = "max" if desc else "min"
            values = self._values_sql(col)
            expr = (
                f"(SELECT {agg_fn}({self._typed(spec)}) FROM {values} AS v(x) "
                f"WHERE {_HAS})"
            )
            orders.append(f"{expr} {'DESC' if desc else 'ASC'} NULLS LAST")
        orders.append("m._ord, m.id")
        partition = (
            f"PARTITION BY {', '.join(f'p.{g}' for g in groups)} " if groups else ""
        )
        score = "m._score" if self._need_score else "NULL::real"
        group_cols = "".join(f"p.{g}, " for g in groups)
        rows = self.conn.execute(
            text(
                f"SELECT * FROM (SELECT {group_cols}m._ord, m.id, "
                f"{score} AS _score, count(*) OVER ({partition.strip()}) AS total, "
                f"row_number() OVER ({partition}ORDER BY {', '.join(orders)}) AS rn "
                f"FROM {parent} AS p JOIN _aggm m ON m.rid = p.rid) AS s "
                f"WHERE rn > {offset} AND rn <= {offset + size} ORDER BY rn"
            )
        ).all()
        docs = self.fetch_docs([(r._ord, r.id) for r in rows])
        includes, excludes = source_params(p)
        result: dict[tuple, dict[str, Any]] = {}
        for row in rows:
            pk = tuple(row[: len(groups)])
            entry = result.setdefault(
                pk,
                {
                    "hits": {
                        "total": {"value": row.total, "relation": "eq"},
                        "max_score": None,
                        "hits": [],
                    }
                },
            )
            name, doc, version = docs[(row._ord, row.id)]
            hit = {"_index": name, "_id": row.id, "_score": _float(row._score)}
            if p.get("version"):
                hit["_version"] = version
            source = filter_source(doc, includes, excludes)
            if source is not None:
                hit["_source"] = source
            entry["hits"]["hits"].append(hit)
            scores = [
                h["_score"] for h in entry["hits"]["hits"] if h["_score"] is not None
            ]
            entry["hits"]["max_score"] = max(scores) if scores else None
        return result

    def _empty(self, agg: Agg) -> dict[str, Any]:
        """The result of an aggregation over no documents."""
        match agg.type:
            case "terms":
                return {
                    "doc_count_error_upper_bound": 0,
                    "sum_other_doc_count": 0,
                    "buckets": [],
                }
            case "date_histogram" | "histogram":
                return {"buckets": []}
            case "range" | "date_range" | "filters":
                buckets = self._select_buckets(agg, {(): []})[()]
                fake = {c.name: {} for c in agg.children}
                return self._bucket_response(
                    agg,
                    self._field_spec(agg.params.get("field", "")),
                    buckets,
                    (),
                    fake,
                    [],
                )
            case "filter" | "missing" | "nested" | "reverse_nested":
                return {
                    "doc_count": 0,
                    **{c.name: self._empty(c) for c in agg.children},
                }
            case "sum":
                return {"value": 0.0}
            case "value_count" | "cardinality":
                return {"value": 0}
            case "stats":
                return {"count": 0, "min": None, "max": None, "avg": None, "sum": 0.0}
            case "percentiles":
                percents = agg.params.get("percents", [1, 5, 25, 50, 75, 95, 99])
                return {"values": {str(float(k)): None for k in percents}}
            case "top_hits":
                return {
                    "hits": {
                        "total": {"value": 0, "relation": "eq"},
                        "max_score": None,
                        "hits": [],
                    }
                }
        return {"value": None}


# -- helpers -------------------------------------------------------------------


def _range_key(low: float | None, high: float | None) -> str:
    return f"{'*' if low is None else low}-{'*' if high is None else high}"


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _sql_type(spec: FieldSpec) -> str:
    return {
        Kind.NUMBER: "numeric",
        Kind.DATE: "timestamptz",
        Kind.BOOLEAN: "int",
    }.get(spec.kind, "text")


def _to_key(spec: FieldSpec, value: Any) -> Any:
    if spec.kind is Kind.BOOLEAN:
        return 1 if value in (True, "true", 1) else 0
    if spec.kind is Kind.KEYWORD:
        return normalize_keyword(spec, value)
    return str(value)


def _tz_name(value: str | None) -> str:
    if not value or value in ("Z", "UTC"):
        return "UTC"
    return value


def _date_fmt(fmt: str | None) -> str | None:
    """Only epoch formats change how bounds parse; Java patterns are ISO-like."""
    if fmt and "epoch" in fmt:
        return fmt
    return None


def _from_pdb(value: float) -> datetime:
    """A ParadeDB date fast field value (µs since 2000-01-01) as a datetime."""
    return datetime.fromtimestamp((value + _PG_EPOCH_US) / 1_000_000, UTC)


def _to_pdb(moment: datetime) -> int:
    """A datetime as a ParadeDB date value (µs since 2000-01-01)."""
    return round(moment.timestamp() * 1_000_000) - _PG_EPOCH_US


def _trunc_floor(aggregator: Aggregator, agg: Agg, moment: datetime) -> datetime:
    """Start of the histogram bucket containing ``moment``."""
    kind, unit = aggregator._interval(agg)
    zone = parse_time_zone(agg.params.get("time_zone"))
    local = moment.astimezone(zone)
    if kind == "fixed":
        secs = float(unit)
        return datetime.fromtimestamp((moment.timestamp() // secs) * secs, UTC)
    if unit == "quarter":
        start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = start.replace(month=3 * ((start.month - 1) // 3) + 1)
        return start.astimezone(UTC)
    codes = {"minute": "m", "hour": "h", "day": "d", "week": "w", "month": "M"}
    code = codes.get(str(unit), "y")
    return _round_down(local, code).astimezone(UTC)


def _format_key(
    spec: FieldSpec | None,
    key: Any,
    fmt: Callable[[datetime], str],
    zone: Any,
    agg_type: str,
) -> dict[str, Any]:
    if isinstance(key, datetime):
        return {"key_as_string": fmt(key.astimezone(zone)), "key": _epoch_ms(key)}
    if spec is not None and spec.kind is Kind.BOOLEAN:
        return {"key": int(key), "key_as_string": "true" if int(key) else "false"}
    if isinstance(key, Decimal):
        if agg_type == "histogram":
            return {"key": float(key)}
        return {"key": _number(key)}
    return {"key": key}


def _range_counts(
    value: dict[str, Any], wanted: list[tuple[float | None, float | None]]
) -> list[int] | None:
    """Counts of a Tantivy range aggregation for the ``wanted`` bounds.

    In order of ``wanted`` (from, to) pairs; ``None`` if one is missing.
    """
    found = {
        (b.get("from"), b.get("to")): int(b.get("doc_count", 0))
        for b in value.get("buckets", [])
    }
    counts = [found.get(bounds) for bounds in wanted]
    if any(c is None for c in counts):
        if not any(found.values()):
            # no matched document has the field: ParadeDB leaves out ranges
            return [0] * len(wanted)
        return None
    return counts  # type: ignore[return-value]


def _null_cut_off(agg: Agg, value: Any) -> bool:
    """Whether a terms result may count missing values as other keys.

    True if, in the result or a sub-result, keys were cut off and the null
    bucket (documents without the field) may be among them.
    """
    if not isinstance(value, dict):
        return False
    buckets = value.get("buckets")
    if not isinstance(buckets, list):
        return False
    if (
        agg.type == "terms"
        and int(value.get("sum_other_doc_count") or 0)
        and all(b.get("key") is not None for b in buckets)
    ):
        return True
    return any(
        _null_cut_off(child, bucket.get(child.name))
        for bucket in buckets
        for child in agg.children
    )


def _terms_ids(agg: Agg) -> set[int]:
    """The terms aggregations of a tree, by id."""
    ids = {id(agg)} if agg.type == "terms" else set()
    for child in agg.children:
        ids |= _terms_ids(child)
    return ids


def _filters_keys(agg: Agg, children: bool = True) -> bool:
    """Whether ``agg`` filters terms keys with ``include`` or ``exclude``.

    With ``children``, sub-aggregations count too.
    """
    own = agg.type == "terms" and ("include" in agg.params or "exclude" in agg.params)
    return own or (children and any(_filters_keys(c) for c in agg.children))


def _included(key: Any, include: Any, exclude: Any) -> bool:
    text_key = "true" if key is True else "false" if key is False else str(key)
    if isinstance(include, dict):
        n = int(include.get("num_partitions", 1))
        p = int(include.get("partition", 0))
        if _partition(text_key, n) != p:
            return False
    elif isinstance(include, list):
        if text_key not in {str(v) for v in include}:
            return False
    elif isinstance(include, str) and not re.fullmatch(include, text_key):
        return False
    if isinstance(exclude, list) and text_key in {str(v) for v in exclude}:
        return False
    if isinstance(exclude, str) and re.fullmatch(exclude, text_key):
        return False
    return True


def _partition(key: str, partitions: int) -> int:
    return zlib.crc32(key.encode()) % partitions


def _terms_order(order: Any) -> Callable[[tuple[Any, int]], Any]:
    items = order if isinstance(order, list) else [order] if order else []
    if not items:
        return lambda b: (-b[1], _sortable(b[0]))
    ((what, direction),) = items[0].items()
    desc = str(direction).lower() == "desc"
    if what == "_key":
        if desc:
            return lambda b: _Reverse(_sortable(b[0]))
        return lambda b: _sortable(b[0])
    if what == "_count":
        return lambda b: ((-b[1] if desc else b[1]), _sortable(b[0]))
    raise UnsupportedQueryError(f"terms order by [{what}] is not supported")


def _sortable(key: Any) -> Any:
    return (0, key) if not isinstance(key, str) else (1, key)


class _Reverse:
    def __init__(self, value: Any) -> None:
        self.value = value

    def __lt__(self, other: "_Reverse") -> bool:
        return self.value > other.value


def _sort_keys(sort: Any) -> list[tuple[str, bool]]:
    if not sort:
        return [("_score", True)]
    items = sort if isinstance(sort, list) else [sort]
    keys = []
    for item in items:
        if isinstance(item, str):
            keys.append((item, item == "_score"))
        else:
            ((name, opts),) = item.items()
            order = opts if isinstance(opts, str) else opts.get("order", "asc")
            keys.append((name, str(order).lower() == "desc"))
    return keys


def _sort_fields(sort: Any) -> list[str]:
    return [k for k, _ in _sort_keys(sort)] if sort else []
