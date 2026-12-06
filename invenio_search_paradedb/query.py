"""Compile the OpenSearch query DSL to ParadeDB queries for one index table.

A compiled query is a :class:`Node`: an optional ParadeDB part and an
optional plain SQL predicate on the projection columns, which must both hold.
ParadeDB evaluates such predicates as heap filters inside its scan.

The ParadeDB part uses pg_search's query syntax with ``@@@`` and ``pdb.*``
functions on the projection fields, e.g.
``(t."f_kw" ->> 'metadata.type') @@@ pdb.term('article')``. ``bool`` queries
are SQL ``AND``/``OR``/``NOT`` of such predicates, which ParadeDB plans as one
scored query. The constructs this syntax has no equivalent for (``dis_max``,
``constant_score`` and boosts of compound queries, ``should`` clauses beside
``must``, ``minimum_should_match`` above 1) are ``paradedb.*`` query trees;
every node also has this tree form (``paradedb.to_search_query_input`` wraps a
``pdb`` query), so that it can be nested in them.

Queries without a ParadeDB equivalent use SQL predicates: wildcards and
regular expressions (other than prefixes), ranges on keywords and
floating-point fields, ``exists`` on text fields and case-insensitive
matching. Inside ``should`` and ``must_not`` clauses such predicates turn the
surrounding clause into SQL, which keeps results correct but drops their
contribution to the score.

All values and field paths are bound parameters.
"""

import fnmatch
import json
import math
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import combinations
from typing import Any

from ._logging import get_logger
from .analysis import Tokenizer
from .datemath import resolve, to_rfc3339
from .exceptions import MapperParsingError, UnsupportedQueryError
from .mapping import (
    FIELD_NAMES,
    KW_COLUMN,
    FieldSpec,
    IndexLayout,
    Kind,
    normalize_boolean,
    normalize_number,
)

log = get_logger()

_INT_TYPES = {"long", "integer", "short", "byte", "unsigned_long"}
_TERMS_LIMIT = 65536  # OpenSearch's index.max_terms_count


def fold(text: str) -> str:
    """ASCII folding (approximation of Lucene's ``asciifolding``)."""
    return "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )


def tokenizer_json(tok: Tokenizer) -> dict[str, Any]:
    """The tokenizer as JSON for ``pdb.match(…, tokenizer => …)``."""
    kind = {"simple": "default", "literal": "raw"}.get(tok.kind, tok.kind)
    result: dict[str, Any] = {"type": kind}
    if kind == "unicode_words":
        result["remove_emojis"] = False
    if tok.kind in ("edge_ngram", "ngram") and tok.args:
        result["min_gram"], result["max_gram"] = tok.args
    for key, value in tok.options:
        if value in ("true", "false"):
            result[key] = value == "true"
        elif value.isdigit():
            result[key] = int(value)
        else:
            result[key] = value
    return result


def simple_tokens(text: str, tok: Tokenizer) -> list[str]:
    """Split text into words the way most tokenizers would."""
    options = dict(tok.options)
    if options.get("lowercase", "true") != "false":
        text = text.lower()
    if options.get("ascii_folding") == "true":
        text = fold(text)
    return [w for w in re.split(r"[^\w]+", text) if w]


def normalize_keyword(spec: FieldSpec, value: Any) -> str:
    """Apply a keyword field's normalizer to a query value."""
    text = value if isinstance(value, str) else _to_text(value)
    if spec.tokenizer.kind == "literal_normalized":
        options = dict(spec.tokenizer.options)
        if options.get("lowercase", "true") != "false":
            text = text.lower()
        if options.get("ascii_folding") == "true":
            text = fold(text)
    return text


def _to_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def minimum_should_match(spec: Any, clauses: int) -> int:
    """Evaluate an OpenSearch ``minimum_should_match`` for ``clauses`` clauses.

    Supports integers, percentages, negative forms and conditional
    combinations such as ``"3<90%"`` and ``"0<1"``.
    """
    if spec is None:
        return 0
    if isinstance(spec, int):
        value = spec
    else:
        text = str(spec).strip()
        if "<" in text:
            value = clauses
            for part in text.split():
                limit, _, rule = part.partition("<")
                if clauses > int(limit):
                    value = minimum_should_match(rule, clauses)
            return max(0, min(value, clauses))
        if text.endswith("%"):
            pct = float(text[:-1])
            count = math.floor(clauses * abs(pct) / 100)
            value = count if pct >= 0 else clauses - count
        else:
            value = int(text)
    if value < 0:
        value = clauses + value
    return max(0, min(value, clauses))


def fuzziness(spec: Any, term: str) -> int | None:
    """Edit distance for a ``fuzziness`` value (``AUTO`` like OpenSearch)."""
    if spec is None:
        return None
    text = str(spec).upper()
    if text.startswith("AUTO"):
        low, high = 3, 6
        if ":" in text:
            low, high = (int(x) for x in text.split(":", 1)[1].split(","))
        length = len(term)
        return 0 if length < low else 1 if length < high else 2
    return min(int(float(text)), 2)


def wildcard_to_regex(pattern: str) -> str:
    """Translate a Lucene wildcard pattern to an anchored POSIX regex."""
    out = []
    escaped = False
    for char in pattern:
        if escaped:
            out.append(re.escape(char))
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "*":
            out.append(".*")
        elif char == "?":
            out.append(".")
        else:
            out.append(re.escape(char))
    return "^" + "".join(out) + "$"


@dataclass
class Params:
    """Bound parameters of one SQL statement."""

    values: dict[str, Any] = field(default_factory=dict)

    def bind(self, value: Any, cast: str | None = None) -> str:
        """Add a parameter and return its placeholder (optionally cast)."""
        name = f"q{len(self.values)}"
        self.values[name] = value
        return f"CAST(:{name} AS {cast})" if cast else f":{name}"


@dataclass(frozen=True)
class Leaf:
    """A query on one field: ``column @@@ query``.

    :param column: SQL of the indexed value, e.g. ``t."f_kw" ->> 'path'``.
    :param field: SQL of the ParadeDB field name, e.g. ``'f_kw.path'``.
    :param query: SQL of the ``pdb.query``.
    """

    column: str
    field: str
    query: str

    def node(self) -> "Node":
        """The leaf as a node: predicate and query tree form."""
        return Node(
            pdb=f"paradedb.to_search_query_input({self.field}, {self.query})",
            pred=f"({self.column}) @@@ {self.query}",
            leaf=self,
        )

    def cast(self, modifier: str) -> "Node":
        """The leaf with its query cast, e.g. ``pdb.boost(2)``."""
        query = f"(({self.query})::{modifier})::pdb.query"
        return Leaf(self.column, self.field, query).node()


@dataclass(frozen=True)
class Node:
    """A compiled query: ParadeDB part AND SQL predicate.

    :param pdb: The ParadeDB part as a query tree
        (``paradedb.searchqueryinput``), matched with ``t.id @@@ …``.
    :param sql: A plain SQL predicate (heap filter).
    :param pred: The ParadeDB part as SQL predicate in pg_search's query
        syntax; preferred over ``pdb`` where set.
    :param leaf: Set for single-field queries, whose boosts and constant
        scores are casts of the ``pdb`` query.
    """

    pdb: str | None = None
    sql: str | None = None
    pred: str | None = None
    leaf: Leaf | None = None

    @property
    def is_pdb(self) -> bool:
        """Whether the query is a pure ParadeDB query (fully scored)."""
        return self.sql is None and self.pdb is not None

    def pdb_predicate(self) -> str | None:
        """The ParadeDB part as SQL predicate."""
        if self.pred is not None:
            return self.pred
        return None if self.pdb is None else f"(t.id @@@ {self.pdb})"

    def predicate(self) -> str:
        """The query as one SQL predicate."""
        parts = []
        if (pdb := self.pdb_predicate()) is not None:
            parts.append(f"({pdb})")
        if self.sql is not None:
            parts.append(f"({self.sql})")
        return " AND ".join(parts) or "TRUE"

    def with_all(self) -> "Node":
        """The node with a ParadeDB part (``ALL`` if it has none)."""
        if self.pdb is not None:
            return self
        return Node(pdb=ALL.pdb, sql=self.sql, pred=ALL.pred)


ALL = Leaf("t.id", "'id'", "pdb.all()").node()
NONE = Leaf("t.id", "'id'", "pdb.empty()").node()


def _array(items: list[str]) -> str:
    return "ARRAY[" + ", ".join(items) + "]::paradedb.searchqueryinput[]"


class QueryCompiler:
    """Compile OpenSearch queries against one index layout.

    :param layout: The index layout.
    :param params: Collects the bound parameters.
    :param index_name: Concrete index name (for ``_index`` queries).
    :param now: The time ``now`` resolves to in date math.
    :param strict: Raise on unsupported queries instead of ignoring them.
    """

    def __init__(
        self,
        layout: IndexLayout,
        params: Params,
        index_name: str,
        now: datetime,
        strict: bool = True,
        table: str | None = None,
    ) -> None:
        """Bind the compiler to an index.

        :param table: Quoted name of the index table; needed for join
            queries (``has_child``, ``has_parent``, ``parent_id``).
        """
        self.layout = layout
        self.params = params
        self.index_name = index_name
        self.now = now
        self.strict = strict
        self.table = table
        # clauses evaluated in SQL, e.g. "wildcard [title]" (FallbackPolicy)
        self.fallbacks: list[str] = []

    # -- helpers -------------------------------------------------------------

    def bind(self, value: Any, cast: str | None = None) -> str:
        """Bind a parameter."""
        return self.params.bind(value, cast)

    def unsupported(self, what: str) -> Node:
        """Raise in strict mode; otherwise match everything and log."""
        if self.strict:
            raise UnsupportedQueryError(f"{what} is not supported by ParadeDB")
        log.warning("unsupported query ignored", query=what, index=self.index_name)
        return ALL

    def spec(self, name: str) -> FieldSpec | None:
        """The mapped field, or ``None``."""
        spec = self.layout.fields.get(name)
        if spec is None or spec.kind is Kind.IGNORED:
            return None
        return spec

    def _field_arg(self, spec: FieldSpec, suffix: str = "") -> str:
        return self.bind(f"{spec.index_field}{suffix}")

    def _leaf(self, spec: FieldSpec, query: str, suffix: str = "") -> Node:
        """``query`` (a ``pdb.query``) on a projected field."""
        column = f't."{spec.column}" ->> {self.bind(spec.path + suffix)}'
        return Leaf(column, self._field_arg(spec, suffix), query).node()

    @staticmethod
    def _id_leaf(query: str) -> Node:
        """``query`` on the document id (the key field)."""
        return Leaf("t.id", "'id'", query).node()

    def _values_sql(self, spec: FieldSpec, path: str | None = None) -> str:
        """``jsonb_array_elements`` over a field's projected value(s)."""
        col = f't."{spec.column}"'
        p = self.bind(path or spec.path)
        value = f"({col} -> {p})"
        return (
            f"jsonb_array_elements(CASE jsonb_typeof({value}) WHEN 'array' "
            f"THEN {value} ELSE jsonb_build_array({value}) END)"
        )

    def _exists_value(
        self, spec: FieldSpec, condition: str, path: str | None = None
    ) -> Node:
        """SQL: some value ``x`` of the field satisfies ``condition``."""
        return Node(
            sql=f"EXISTS (SELECT 1 FROM {self._values_sql(spec, path)} AS v(x) "
            f"WHERE {condition})"
        )

    def _boost(self, node: Node, boost: Any) -> Node:
        if boost is None or float(boost) == 1.0 or node.pdb is None:
            return node
        if node.leaf is not None and node.sql is None:
            return node.leaf.cast(f"pdb.boost({float(boost)})")
        return Node(pdb=f"paradedb.boost({float(boost)}, {node.pdb})", sql=node.sql)

    @staticmethod
    def _unwrap(body: Any, key: str = "query") -> tuple[str, dict[str, Any]]:
        """Split ``{field: value}`` / ``{field: {key: value, …}}``."""
        if not isinstance(body, dict):
            raise UnsupportedQueryError("malformed query")
        items = [(k, v) for k, v in body.items() if k not in ("boost", "_name")]
        if len(items) != 1:
            raise UnsupportedQueryError(f"query must name exactly one field: {body}")
        name, value = items[0]
        if not isinstance(value, dict):
            value = {key: value}
        return name, value

    # -- entry point -------------------------------------------------------

    def compile(self, query: dict[str, Any] | None) -> Node:
        """Compile one query clause."""
        if not query:
            return ALL
        if not isinstance(query, dict) or len(query) != 1:
            raise UnsupportedQueryError(f"malformed query: {query!r}")
        ((name, body),) = query.items()
        handler = getattr(self, f"q_{name}", None)
        if handler is None:
            return self.unsupported(f"query [{name}]")
        before = len(self.fallbacks)
        node = handler(body or {})
        if node.sql is not None and len(self.fallbacks) == before:
            # this clause, not one of its sub-queries, needs SQL
            self.fallbacks.append(f"{name} [{_clause_field(body)}]")
        return node

    # -- compound queries ------------------------------------------------------

    def q_bool(self, body: dict[str, Any]) -> Node:
        """``bool`` with ``must``, ``filter``, ``should``, ``must_not``."""

        def clauses(key: str) -> list[Node]:
            value = body.get(key) or []
            items = value if isinstance(value, list) else [value]
            return [self.compile(item) for item in items]

        must, filters = clauses("must"), clauses("filter")
        should, must_not = clauses("should"), clauses("must_not")
        default = 0 if (must or filters) else 1
        msm = body.get("minimum_should_match")
        required = (
            (minimum_should_match(msm, len(should)) if msm is not None else default)
            if should
            else 0
        )
        node = combine(must, filters, should, must_not, required)
        return self._boost(node, body.get("boost"))

    def q_constant_score(self, body: dict[str, Any]) -> Node:
        """``constant_score``: the filter, scored with ``boost``."""
        inner = self.compile(body.get("filter")).with_all()
        score = float(body.get("boost", 1.0))
        if inner.leaf is not None and inner.sql is None:
            return inner.leaf.cast(f"pdb.const({score})")
        return Node(pdb=f"paradedb.const_score({score}, {inner.pdb})", sql=inner.sql)

    def q_dis_max(self, body: dict[str, Any]) -> Node:
        """``dis_max``: best clause plus ``tie_breaker`` × the others."""
        nodes = [self.compile(q) for q in body.get("queries", [])]
        node = disjunction(nodes, float(body.get("tie_breaker", 0.0)))
        return self._boost(node, body.get("boost"))

    def q_boosting(self, body: dict[str, Any]) -> Node:
        """``boosting``: the positive query (demotion is not supported)."""
        log.debug("boosting: negative query ignored", index=self.index_name)
        return self.compile(body.get("positive"))

    def q_function_score(self, body: dict[str, Any]) -> Node:
        """``function_score``: the query; score functions are ignored."""
        if body.get("functions") or body.get("script_score"):
            log.debug("function_score: functions ignored", index=self.index_name)
        node = self.compile(body.get("query") or {"match_all": {}})
        if body.get("min_score") is not None:
            return self.unsupported("function_score.min_score")
        return self._boost(node, body.get("boost"))

    def q_nested(self, body: dict[str, Any]) -> Node:
        """``nested``: evaluated on the flattened values (best effort).

        Conditions on different fields are not required to hold for the same
        nested object.
        """
        return self.compile(body.get("query"))

    # -- join queries --------------------------------------------------------

    def join_field(self) -> FieldSpec | None:
        """The index's ``join`` field, if any."""
        return next((s for s in self.layout.fields.values() if s.type == "join"), None)

    def _join_paths(self) -> tuple[str, str, str] | None:
        """``(relation name SQL, parent id SQL, column)`` of the join field."""
        spec = self.join_field()
        if spec is None or self.table is None:
            return None
        col = f't."{spec.column}"'
        name = (
            f"COALESCE({col} ->> {self.bind(spec.path + '.name')}, "
            f"{col} ->> {self.bind(spec.path)})"
        )
        parent = f"({col} ->> {self.bind(spec.path + '.parent')})"
        return name, parent, col

    def q_has_child(self, body: dict[str, Any]) -> Node:
        """``has_child``: parents with matching children (join field)."""
        paths = self._join_paths()
        if paths is None:
            return NONE
        name, parent, _ = paths
        child = self.compile(body.get("query") or {"match_all": {}}).predicate()
        having = []
        if body.get("min_children") is not None:
            having.append(f"count(*) >= {int(body['min_children'])}")
        if body.get("max_children") is not None:
            having.append(f"count(*) <= {int(body['max_children'])}")
        group = f" GROUP BY {parent} HAVING {' AND '.join(having)}" if having else ""
        relation = self.bind(str(body.get("type", "")))
        return Node(
            sql=f"t.id IN (SELECT {parent} FROM {self.table} AS t "
            f"WHERE {child} AND {name} = {relation}{group})"
        )

    def q_has_parent(self, body: dict[str, Any]) -> Node:
        """``has_parent``: children whose parent matches (join field)."""
        paths = self._join_paths()
        if paths is None:
            return NONE
        name, parent, _ = paths
        parent_query = self.compile(body.get("query") or {"match_all": {}})
        relation = self.bind(str(body.get("parent_type", "")))
        return Node(
            sql=f"{parent} IN (SELECT t.id FROM {self.table} AS t "
            f"WHERE {parent_query.predicate()} AND {name} = {relation})"
        )

    def q_parent_id(self, body: dict[str, Any]) -> Node:
        """``parent_id``: children of a given parent."""
        paths = self._join_paths()
        if paths is None:
            return NONE
        name, parent, _ = paths
        relation = self.bind(str(body.get("type", "")))
        parent_id = self.bind(str(body.get("id", "")))
        return Node(sql=f"{name} = {relation} AND {parent} = {parent_id}")

    # -- full-text queries -------------------------------------------------

    def q_match_all(self, body: dict[str, Any]) -> Node:
        """``match_all``."""
        return self._boost(ALL, body.get("boost"))

    def q_match_none(self, body: dict[str, Any]) -> Node:
        """``match_none``."""
        return NONE

    def q_match(self, body: dict[str, Any]) -> Node:
        """``match``: analysed full-text match."""
        name, opts = self._unwrap(body)
        spec = self.spec(name)
        if spec is None:
            return self._special_term(name, opts.get("query"), NONE)
        node = self.match(spec, opts.get("query"), opts)
        return self._boost(node, opts.get("boost"))

    def match(self, spec: FieldSpec, query: Any, opts: dict[str, Any]) -> Node:
        """``match`` against one field (also used by multi_match)."""
        if query is None:
            return NONE
        if spec.kind is not Kind.TEXT:
            return self.term_value(spec, query, lenient=opts.get("lenient", False))
        text = query if isinstance(query, str) else _to_text(query)
        search = spec.search_tokenizer
        if opts.get("analyzer"):
            search = self.layout.analysis.analyzer(opts["analyzer"])
        distance = fuzziness(opts.get("fuzziness"), text)
        msm = opts.get("minimum_should_match")
        operator = str(opts.get("operator", "or")).lower()
        if msm is not None:
            words = simple_tokens(text, search)
            nodes = [self._match_one(spec, w, search, distance, False) for w in words]
            required = minimum_should_match(msm, len(nodes))
            if operator == "and":
                required = len(nodes)
            return combine([], [], nodes, [], max(required, 1) if nodes else 0)
        return self._match_one(spec, text, search, distance, operator == "and")

    def _match_one(
        self,
        spec: FieldSpec,
        text: str,
        search: Tokenizer,
        distance: int | None,
        conjunction: bool,
    ) -> Node:
        args = [self.bind(text)]
        if search != spec.tokenizer:
            args.append(
                f"tokenizer => {self.bind(json.dumps(tokenizer_json(search)), 'jsonb')}"
            )
        if distance:
            args.append(f"distance => {int(distance)}")
        if conjunction:
            args.append("conjunction_mode => true")
        return self._leaf(spec, f"pdb.match({', '.join(args)})")

    def q_match_phrase(self, body: dict[str, Any]) -> Node:
        """``match_phrase`` (with ``slop``)."""
        name, opts = self._unwrap(body)
        spec = self.spec(name)
        if spec is None:
            return NONE
        node = self.phrase(spec, opts.get("query"), int(opts.get("slop", 0)))
        return self._boost(node, opts.get("boost"))

    def phrase(self, spec: FieldSpec, query: Any, slop: int = 0) -> Node:
        """A phrase query on one field."""
        if spec.kind is not Kind.TEXT:
            return self.term_value(spec, query, lenient=True)
        phrase = f"pdb.phrase({self.bind(_to_text(query))})"
        if slop:
            phrase = f"({phrase}::pdb.slop({int(slop)}))::pdb.query"
        return self._leaf(spec, phrase)

    def q_match_phrase_prefix(self, body: dict[str, Any]) -> Node:
        """``match_phrase_prefix``: a phrase whose last word is a prefix."""
        name, opts = self._unwrap(body)
        spec = self.spec(name)
        if spec is None:
            return NONE
        return self._boost(
            self.phrase_prefix(spec, opts.get("query")), opts.get("boost")
        )

    def phrase_prefix(self, spec: FieldSpec, query: Any) -> Node:
        """A phrase-prefix query on one field."""
        if spec.kind is not Kind.TEXT:
            return self.prefix(spec, _to_text(query))
        words = simple_tokens(_to_text(query), spec.search_tokenizer)
        if not words:
            return NONE
        return self._leaf(spec, f"pdb.phrase_prefix({self.bind(words, 'text[]')})")

    def q_match_bool_prefix(self, body: dict[str, Any]) -> Node:
        """``match_bool_prefix``: words as terms, the last one as prefix."""
        name, opts = self._unwrap(body)
        spec = self.spec(name)
        if spec is None:
            return NONE
        return self._boost(
            self.bool_prefix(spec, opts.get("query"), opts), opts.get("boost")
        )

    def bool_prefix(self, spec: FieldSpec, query: Any, opts: dict[str, Any]) -> Node:
        """``match_bool_prefix`` against one field."""
        if spec.kind is not Kind.TEXT:
            return self.prefix(spec, _to_text(query))
        words = simple_tokens(_to_text(query), spec.search_tokenizer)
        if not words:
            return NONE
        distance = fuzziness(opts.get("fuzziness"), words[0])
        nodes = [
            self._match_one(spec, w, spec.search_tokenizer, distance, False)
            for w in words[:-1]
        ]
        last = self.bind([words[-1]], "text[]")
        nodes.append(self._leaf(spec, f"pdb.phrase_prefix({last})"))
        operator = str(opts.get("operator", "or")).lower()
        if operator == "and":
            return combine(nodes, [], [], [], 0)
        msm = opts.get("minimum_should_match")
        required = minimum_should_match(msm, len(nodes)) if msm is not None else 1
        return combine([], [], nodes, [], max(required, 1))

    def q_multi_match(self, body: dict[str, Any]) -> Node:
        """``multi_match`` (best_fields, most_fields, cross_fields, phrase…)."""
        query = body.get("query")
        if query is None:
            return NONE
        fields = self.expand_fields(body.get("fields"))
        mtype = body.get("type", "best_fields")
        tie = float(body.get("tie_breaker", 0.3 if mtype == "cross_fields" else 0.0))
        opts = {
            k: body[k]
            for k in ("operator", "fuzziness", "minimum_should_match", "analyzer")
            if k in body
        }
        opts["lenient"] = True

        def per_field(fn: Callable[[FieldSpec, float], Node]) -> list[Node]:
            return [self._boost(fn(spec, boost), boost) for spec, boost in fields]

        if mtype == "cross_fields":
            text = _to_text(query)
            words = text.split()
            word_nodes = [
                disjunction(
                    per_field(lambda s, b, w=w: self.match(s, w, {"lenient": True})),
                    tie,
                )
                for w in words
            ]
            operator = str(body.get("operator", "or")).lower()
            if operator == "and":
                node = combine(word_nodes, [], [], [], 0)
            else:
                msm = body.get("minimum_should_match")
                required = minimum_should_match(msm, len(word_nodes)) if msm else 1
                node = combine([], [], word_nodes, [], max(required, 1))
        elif mtype in ("phrase", "phrase_prefix"):
            fn = (
                (lambda s, b: self.phrase(s, query, int(body.get("slop", 0))))
                if mtype == "phrase"
                else (lambda s, b: self.phrase_prefix(s, query))
            )
            node = disjunction(per_field(fn), tie)
        elif mtype == "bool_prefix":
            node = combine(
                [], [], per_field(lambda s, b: self.bool_prefix(s, query, opts)), [], 1
            )
        elif mtype == "most_fields":
            node = combine(
                [], [], per_field(lambda s, b: self.match(s, query, opts)), [], 1
            )
        else:
            node = disjunction(per_field(lambda s, b: self.match(s, query, opts)), tie)
        return self._boost(node, body.get("boost"))

    def expand_fields(
        self, fields: list[str] | str | None, explicit: bool = False
    ) -> list[tuple[FieldSpec, float]]:
        """Resolve ``["title^2", "metadata.*"]`` to mapped fields and boosts.

        Without fields, ``index.query.default_field`` or all text and keyword
        fields are used, like OpenSearch. An explicit field name that is an
        object (``metadata.creators``) expands to the fields below it.
        """
        if not fields and not explicit:
            index = self.layout.settings.get("index", {})
            fields = (
                index.get("query", {}).get("default_field")
                or self.layout.settings.get("index.query.default_field")
                or ["*"]
            )
        if isinstance(fields, str):
            fields = [fields]
        result: dict[str, tuple[FieldSpec, float]] = {}
        for entry in fields:
            pattern, _, boost = entry.partition("^")
            weight = float(boost) if boost else 1.0
            if "*" in pattern:
                for path, spec in self.layout.fields.items():
                    if spec.kind in (Kind.TEXT, Kind.KEYWORD) and fnmatch.fnmatchcase(
                        path, pattern
                    ):
                        result.setdefault(path, (spec, weight))
            elif spec := self.spec(pattern):
                result[pattern] = (spec, weight)
            elif explicit:
                for path, spec in self.layout.fields.items():
                    if path.startswith(pattern + ".") and spec.kind in (
                        Kind.TEXT,
                        Kind.KEYWORD,
                    ):
                        result.setdefault(path, (spec, weight))
        return list(result.values())

    def q_query_string(self, body: dict[str, Any]) -> Node:
        """``query_string``: Lucene syntax, parsed with luqum."""
        from .lucene import query_string_to_dsl

        defaults = self.expand_fields(body.get("fields") or body.get("default_field"))
        dsl = query_string_to_dsl(
            body, defaults, lambda name: self.expand_fields([name], explicit=True)
        )
        return self._boost(self.compile(dsl), body.get("boost"))

    # -- term-level queries ------------------------------------------------

    def _special_term(self, name: str, value: Any, default: Node) -> Node:
        """``_id`` and ``_index`` pseudo-fields."""
        if name == "_id":
            return self._id_leaf(f"pdb.term({self.bind(_to_text(value))})")
        if name == "_index":
            return ALL if _to_text(value) == self.index_name else NONE
        return default

    def q_term(self, body: dict[str, Any]) -> Node:
        """``term``: exact value (not analysed)."""
        name, opts = self._unwrap(body, "value")
        value = opts.get("value")
        spec = self.spec(name)
        if spec is None:
            return self._special_term(name, value, NONE)
        if opts.get("case_insensitive") and spec.kind in (Kind.KEYWORD, Kind.TEXT):
            node = self._exists_value(
                spec, f"lower(x #>> '{{}}') = lower({self.bind(_to_text(value))})"
            )
        else:
            node = self.term_value(spec, value)
        return self._boost(node, opts.get("boost"))

    def term_value(self, spec: FieldSpec, value: Any, lenient: bool = False) -> Node:
        """An exact-value query on one field, typed by the field kind."""
        try:
            match spec.kind:
                case Kind.KEYWORD:
                    v = self.bind(normalize_keyword(spec, value))
                    return self._leaf(spec, f"pdb.term({v})")
                case Kind.TEXT:
                    v = self.bind(_to_text(value))
                    return self._leaf(spec, f"pdb.term({v})")
                case Kind.NUMBER:
                    number = normalize_number(value, "double")
                    if spec.type in _INT_TYPES:
                        if number != int(number):
                            return NONE
                        v = self.bind(int(number), "bigint")
                        return self._leaf(spec, f"pdb.term({v})")
                    v = self.bind(str(number), "numeric")
                    return self._exists_value(spec, f"(x #>> '{{}}')::numeric = {v}")
                case Kind.DATE:
                    moment = to_rfc3339(
                        resolve(value, self.now, date_format=spec.date_format)
                    )
                    v = self.bind(moment, "timestamptz")
                    return self._leaf(spec, f"pdb.term({v})")
                case Kind.BOOLEAN:
                    v = self.bind(normalize_boolean(value), "boolean")
                    return self._leaf(spec, f"pdb.term({v})")
                case Kind.RANGE:
                    return self._range_field(
                        spec, {"gte": value, "lte": value}, "intersects"
                    )
        except MapperParsingError as exc:
            if lenient:
                return NONE
            raise UnsupportedQueryError(
                f"failed to create query for field [{spec.path}]: {exc.reason}"
            ) from exc
        return NONE

    def q_terms(self, body: dict[str, Any]) -> Node:
        """``terms``: any of several exact values."""
        name, values = self._unwrap(body, "value")
        values = values.get("value")
        if isinstance(values, dict):
            return self.unsupported("terms lookup")
        values = list(values or [])
        if len(values) > _TERMS_LIMIT:
            raise UnsupportedQueryError("too many terms")
        if not values:
            return NONE
        spec = self.spec(name)
        if name == "_id":
            array = self.bind([_to_text(v) for v in values], "text[]")
            return self._boost(
                self._id_leaf(f"pdb.term_set({array})"), body.get("boost")
            )
        if spec is None:
            return NONE
        if spec.kind is Kind.KEYWORD or spec.kind is Kind.TEXT:
            texts = [
                normalize_keyword(spec, v) if spec.kind is Kind.KEYWORD else _to_text(v)
                for v in values
            ]
            array = self.bind(texts, "text[]")
            node = self._leaf(spec, f"pdb.term_set({array})")
        elif spec.kind is Kind.NUMBER and spec.type in _INT_TYPES:
            ints = [
                int(n)
                for n in (normalize_number(v, "double") for v in values)
                if n == int(n)
            ]
            if not ints:
                return NONE
            array = self.bind(ints, "bigint[]")
            node = self._leaf(spec, f"pdb.term_set({array})")
        else:
            node = combine([], [], [self.term_value(spec, v) for v in values], [], 1)
        return self._boost(node, body.get("boost"))

    def q_ids(self, body: dict[str, Any]) -> Node:
        """``ids``."""
        values = [_to_text(v) for v in body.get("values", [])]
        if not values:
            return NONE
        return self._id_leaf(f"pdb.term_set({self.bind(values, 'text[]')})")

    def q_exists(self, body: dict[str, Any]) -> Node:
        """``exists``: the field (or any field of an object) has a value."""
        name = body.get("field", "")
        if name in ("_id", "_index"):
            return ALL
        specs = [
            s
            for p, s in self.layout.fields.items()
            if (p == name or p.startswith(name + ".")) and s.kind is not Kind.IGNORED
        ]
        nodes = [self._exists_one(s) for s in specs]
        if not nodes:
            return NONE
        return combine([], [], nodes, [], 1) if len(nodes) > 1 else nodes[0]

    def _exists_one(self, spec: FieldSpec) -> Node:
        if spec.kind is Kind.RANGE:
            return combine(
                [],
                [],
                [
                    self._leaf(spec, "pdb.exists()", ".gte"),
                    self._leaf(spec, "pdb.exists()", ".lte"),
                ],
                [],
                1,
            )
        if spec.tokenizer.kind in ("literal", "literal_normalized"):
            return self._leaf(spec, "pdb.exists()")
        if spec.path in self.layout.field_names:
            # the documents list their text fields (index.paradedb.field_names)
            return Leaf(
                f't."{KW_COLUMN}" ->> {self.bind(FIELD_NAMES)}',
                self.bind(f"{KW_COLUMN}.{FIELD_NAMES}"),
                f"pdb.term({self.bind(spec.path)})",
            ).node()
        # only fast (literal) JSON fields support exists queries
        return Node(sql=f't."{spec.column}" ? {self.bind(spec.path)}')

    def q_range(self, body: dict[str, Any]) -> Node:
        """``range`` on numbers, dates, keywords and range fields."""
        name, opts = self._unwrap(body)
        spec = self.spec(name)
        if spec is None:
            return NONE
        bounds = {
            k: opts[k] for k in ("gte", "gt", "lte", "lt") if opts.get(k) is not None
        }
        for legacy, key in (("from", "gte"), ("to", "lte")):
            if opts.get(legacy) is not None:
                inclusive = opts.get(
                    "include_lower" if legacy == "from" else "include_upper", True
                )
                bounds[key if inclusive else key[:2]] = opts[legacy]
        try:
            match spec.kind:
                case Kind.DATE:
                    node = self._date_range(spec, bounds, opts)
                case Kind.NUMBER:
                    node = self._number_range(spec, bounds)
                case Kind.RANGE:
                    node = self._range_field(
                        spec, bounds, opts.get("relation", "intersects"), opts
                    )
                case Kind.KEYWORD | Kind.TEXT:
                    node = self._string_range(spec, bounds)
                case _:
                    node = NONE
        except MapperParsingError as exc:
            raise UnsupportedQueryError(
                f"failed to create range query for [{name}]: {exc.reason}"
            ) from exc
        return self._boost(node, opts.get("boost"))

    def _date_bounds(
        self, bounds: dict[str, Any], opts: dict[str, Any], fmt: str | None
    ) -> tuple[str | None, str | None, str]:
        tz = opts.get("time_zone")
        fmt = opts.get("format") or fmt
        lower = upper = None
        if "gte" in bounds:
            lower = resolve(bounds["gte"], self.now, False, tz, fmt)
        elif "gt" in bounds:
            lower = resolve(bounds["gt"], self.now, True, tz, fmt)
        if "lte" in bounds:
            upper = resolve(bounds["lte"], self.now, True, tz, fmt)
        elif "lt" in bounds:
            upper = resolve(bounds["lt"], self.now, False, tz, fmt)
        flags = ("(" if "gt" in bounds and "gte" not in bounds else "[") + (
            "]" if "lte" in bounds else ")"
        )
        return (
            to_rfc3339(lower) if lower else None,
            to_rfc3339(upper) if upper else None,
            flags,
        )

    def _date_range(
        self, spec: FieldSpec, bounds: dict[str, Any], opts: dict[str, Any]
    ) -> Node:
        lower, upper, flags = self._date_bounds(bounds, opts, spec.date_format)
        rng = (
            f"tstzrange({self.bind(lower, 'timestamptz')}, "
            f"{self.bind(upper, 'timestamptz')}, {self.bind(flags)})"
        )
        return self._leaf(spec, f"pdb.range({rng})")

    def _number_range(self, spec: FieldSpec, bounds: dict[str, Any]) -> Node:
        nums = {k: normalize_number(v, "double") for k, v in bounds.items()}
        if spec.type in _INT_TYPES:
            lower = upper = None
            if "gte" in nums:
                lower = math.ceil(nums["gte"])
            elif "gt" in nums:
                lower = math.floor(nums["gt"]) + 1
            if "lte" in nums:
                upper = math.floor(nums["lte"])
            elif "lt" in nums:
                upper = math.ceil(nums["lt"]) - 1
            if lower is not None and upper is not None and lower > upper:
                return NONE
            rng = (
                f"int8range({self.bind(lower, 'bigint')}, "
                f"{self.bind(upper, 'bigint')}, '[]')"
            )
            return self._leaf(spec, f"pdb.range({rng})")
        ops = {"gte": ">=", "gt": ">", "lte": "<=", "lt": "<"}
        conditions = [
            f"(x #>> '{{}}')::numeric {ops[k]} {self.bind(str(v), 'numeric')}"
            for k, v in nums.items()
        ]
        return self._exists_value(spec, " AND ".join(conditions) or "TRUE")

    def _string_range(self, spec: FieldSpec, bounds: dict[str, Any]) -> Node:
        ops = {"gte": ">=", "gt": ">", "lte": "<=", "lt": "<"}
        conditions = []
        for k, v in bounds.items():
            value = self.bind(normalize_keyword(spec, v))
            conditions.append(f"(x #>> '{{}}') COLLATE \"C\" {ops[k]} {value}")
        return self._exists_value(spec, " AND ".join(conditions) or "TRUE")

    def _range_field(
        self,
        spec: FieldSpec,
        bounds: dict[str, Any],
        relation: str,
        opts: dict[str, Any] | None = None,
    ) -> Node:
        """Queries on ``*_range`` fields (stored as ``.gte``/``.lte``)."""
        if spec.type != "date_range":
            return self.unsupported(f"range query on {spec.type}")
        lower, upper, flags = self._date_bounds(bounds, opts or {}, spec.date_format)
        field_lo, field_hi = ".gte", ".lte"

        def cmp(
            suffix: str, low: str | None, high: str | None, missing_ok: bool
        ) -> Node:
            if low is None and high is None:
                return ALL
            lo, hi = self.bind(low, "timestamptz"), self.bind(high, "timestamptz")
            node = self._leaf(spec, f"pdb.range(tstzrange({lo}, {hi}, '[]'))", suffix)
            if not missing_ok:
                return node
            missing = self._leaf(spec, "pdb.exists()", suffix)
            return combine([], [], [node, combine([ALL], [], [], [missing], 0)], [], 1)

        # documents without the field never match
        has_field = self._exists_one(spec)
        if relation == "within":
            # field range inside [lower, upper]
            clauses = [
                cmp(field_lo, lower, None, False),
                cmp(field_hi, None, upper, False),
            ]
        elif relation == "contains":
            clauses = [
                cmp(field_lo, None, lower, True),
                cmp(field_hi, upper, None, True),
            ]
        else:
            # intersects: field.gte <= upper AND field.lte >= lower
            clauses = [
                cmp(field_lo, None, upper, True),
                cmp(field_hi, lower, None, True),
            ]
        return combine([has_field, *clauses], [], [], [], 0)

    def q_prefix(self, body: dict[str, Any]) -> Node:
        """``prefix``."""
        name, opts = self._unwrap(body, "value")
        spec = self.spec(name)
        if spec is None:
            return NONE
        value = _to_text(opts.get("value", ""))
        if opts.get("case_insensitive"):
            regex = "^" + re.escape(value.lower()) + ".*$"
            return self._regex(spec, regex, case_insensitive=True)
        return self._boost(self.prefix(spec, value), opts.get("boost"))

    def prefix(self, spec: FieldSpec, value: str) -> Node:
        """Prefix match on terms of a field."""
        if spec.kind is Kind.TEXT:
            words = [
                (
                    value.lower()
                    if dict(spec.tokenizer.options).get("lowercase", "true") != "false"
                    else value
                )
            ]
            return self._leaf(spec, f"pdb.phrase_prefix({self.bind(words, 'text[]')})")
        if spec.kind is Kind.KEYWORD:
            v = self.bind(normalize_keyword(spec, value))
            return self._leaf(spec, f"pdb.fuzzy_term({v}, 0, true, true)")
        return NONE

    def q_wildcard(self, body: dict[str, Any]) -> Node:
        """``wildcard`` (``*`` and ``?``)."""
        name, opts = self._unwrap(body, "value")
        spec = self.spec(name)
        if spec is None:
            return NONE
        pattern = _to_text(opts.get("value", opts.get("wildcard", "")))
        insensitive = bool(opts.get("case_insensitive"))
        return self._boost(self.wildcard(spec, pattern, insensitive), opts.get("boost"))

    def wildcard(
        self, spec: FieldSpec, pattern: str, insensitive: bool = False
    ) -> Node:
        """A wildcard query on one field."""
        if pattern == "*":
            return self._exists_one(spec)
        body = pattern[:-1]
        if (
            pattern.endswith("*")
            and not re.search(r"(?<!\\)[*?]", body)
            and not insensitive
        ):
            return self.prefix(spec, body.replace("\\", ""))
        if (
            spec.kind is Kind.TEXT
            and dict(spec.tokenizer.options).get("lowercase", "true") != "false"
        ):
            pattern = pattern.lower()
        return self._regex(spec, wildcard_to_regex(pattern), insensitive)

    def q_regexp(self, body: dict[str, Any]) -> Node:
        """``regexp`` (POSIX-compatible subset of Lucene's syntax)."""
        name, opts = self._unwrap(body, "value")
        spec = self.spec(name)
        if spec is None:
            return NONE
        regex = "^(" + _to_text(opts.get("value", "")) + ")$"
        node = self._regex(spec, regex, bool(opts.get("case_insensitive")))
        return self._boost(node, opts.get("boost"))

    def _regex(
        self, spec: FieldSpec, regex: str, case_insensitive: bool = False
    ) -> Node:
        op = "~*" if case_insensitive else "~"
        r = self.bind(regex)
        value = "(x #>> '{}')"
        if spec.kind is Kind.KEYWORD and spec.tokenizer.kind == "literal_normalized":
            # stored values are normalised by ParadeDB, not in the projection
            if dict(spec.tokenizer.options).get("lowercase", "true") != "false":
                value = f"lower({value})"
                r = self.bind(regex.lower())
        if spec.kind is Kind.TEXT:
            # match the regex against the words of each value
            return self._exists_value(
                spec,
                f"EXISTS (SELECT 1 FROM regexp_split_to_table(lower(x #>> '{{}}'), "
                f"'[^[:alnum:]_]+') AS w WHERE w {op} {r})",
            )
        return self._exists_value(spec, f"{value} {op} {r}")

    def q_fuzzy(self, body: dict[str, Any]) -> Node:
        """``fuzzy``."""
        name, opts = self._unwrap(body, "value")
        spec = self.spec(name)
        if spec is None:
            return NONE
        value = _to_text(opts.get("value", ""))
        distance = fuzziness(opts.get("fuzziness", "AUTO"), value) or 0
        if spec.kind is Kind.KEYWORD:
            value = normalize_keyword(spec, value)
        elif spec.kind is Kind.TEXT:
            value = value.lower()
        else:
            return self.term_value(spec, value, lenient=True)
        transpositions = "true" if opts.get("transpositions", True) else "false"
        node = self._leaf(
            spec,
            f"pdb.fuzzy_term({self.bind(value)}, {int(distance)}, "
            f"{transpositions}, false)",
        )
        return self._boost(node, opts.get("boost"))


def combine(
    must: list[Node],
    filters: list[Node],
    should: list[Node],
    must_not: list[Node],
    required_should: int,
) -> Node:
    """Combine clauses like a ``bool`` query.

    :param required_should: How many ``should`` clauses must match.
    """
    pdb_must = [n.pdb for n in must if n.pdb is not None]
    pdb_must += [
        f"paradedb.const_score(0, {n.pdb})" for n in filters if n.pdb is not None
    ]
    sql = [n.sql for n in must + filters if n.sql is not None]
    pdb_should: list[str] = []
    pdb_must_not: list[str] = []

    if should:
        if all(n.is_pdb or n.pdb is None and n.sql is None for n in should):
            pdb_should = [n.pdb or "paradedb.all()" for n in should]
        else:
            # Mixed clauses: require them in SQL (ParadeDB evaluates `@@@`
            # inside OR/AND/NOT, but not inside other expressions), and keep
            # the ParadeDB parts for scoring.
            if required_should > 0:
                sql.append(_at_least(should, required_should))
            pdb_should = [n.pdb for n in should if n.is_pdb]
            if not pdb_must:
                pdb_must = ["paradedb.const_score(0, paradedb.all())"]
            required_should = 0
    for n in must_not:
        if n.is_pdb:
            pdb_must_not.append(n.pdb)  # type: ignore[arg-type]
        else:
            sql.append(f"NOT ({n.predicate()})")

    if not (must or filters or should or must_not or sql):
        return ALL
    if not pdb_must and not pdb_should and (pdb_must_not or not sql):
        pdb_must = [ALL.pdb]  # type: ignore[list-item]
    if pdb_should and not pdb_must and required_should == 0:
        # all should clauses optional: match everything, score by should
        pdb_must = ["paradedb.const_score(0, paradedb.all())"]

    pdb: str | None
    if not (pdb_must or pdb_should or pdb_must_not):
        pdb = None
    elif len(pdb_must) == 1 and not pdb_should and not pdb_must_not:
        pdb = pdb_must[0]
    elif (
        len(pdb_should) == 1
        and not pdb_must
        and not pdb_must_not
        and required_should <= 1
    ):
        pdb = pdb_should[0]
    else:
        args = []
        if pdb_must:
            args.append(f"must => {_array(pdb_must)}")
        if pdb_should:
            args.append(f"should => {_array(pdb_should)}")
        if pdb_must_not:
            args.append(f"must_not => {_array(pdb_must_not)}")
        if pdb_should and (required_should > 1 or (required_should and pdb_must)):
            args.append(f"minimum_should_match => {int(required_should)}")
        pdb = f"paradedb.boolean({', '.join(args)})"
    node_sql = " AND ".join(f"({s})" for s in sql) if sql else None
    pred = _bool_predicate(must, filters, should, must_not, required_should, pdb)
    leaf = None
    single = [n for n in must + filters + should + must_not if n.pdb is not None]
    if len(single) == 1 and single[0].pdb == pdb and single[0] in must + should:
        leaf, pred = single[0].leaf, single[0].pred  # the clause itself
    return Node(pdb=pdb, sql=node_sql, pred=pred, leaf=leaf)


def _zero_score(node: Node) -> str:
    """A ``filter`` clause: matches like ``node``, adds nothing to the score."""
    if node.leaf is not None:
        return node.leaf.cast("pdb.const(0)").pred  # type: ignore[return-value]
    return f"t.id @@@ paradedb.const_score(0, {node.pdb})"


def _bool_predicate(
    must: list[Node],
    filters: list[Node],
    should: list[Node],
    must_not: list[Node],
    required_should: int,
    pdb: str | None,
) -> str | None:
    """The ParadeDB part of a ``bool`` as SQL ``AND``/``NOT`` or ``OR``.

    Only where SQL logic means the same as the ``paradedb.boolean`` tree,
    scores included: ``must`` (scored), ``filter`` (score 0) and
    ``must_not`` clauses, or ``should`` clauses alone of which one must
    match. Otherwise ``None``: the tree form is used.
    """
    if pdb is None:
        return None
    clauses = [n for n in must + filters + should + must_not if n.pdb is not None]
    if any(n.pdb_predicate() is None for n in clauses):
        return None
    if not should:
        positive = [n.pdb_predicate() for n in must if n.pdb is not None]
        positive += [_zero_score(n) for n in filters if n.pdb is not None]
        negative = [f"NOT ({n.pdb_predicate()})" for n in must_not if n.is_pdb]
        if not positive:
            positive = [ALL.pred]  # type: ignore[list-item]
        return " AND ".join(f"({p})" for p in positive + negative)
    if (
        not (must or filters or must_not)
        and required_should == 1
        and all(n.is_pdb for n in should)
    ):
        return " OR ".join(f"({n.pdb_predicate()})" for n in should)
    return None


def _at_least(nodes: list[Node], required: int) -> str:
    """SQL: at least ``required`` of the nodes match."""
    preds = [f"({n.predicate()})" for n in nodes]
    if required == 1:
        return " OR ".join(preds)
    if len(nodes) > 8:
        raise UnsupportedQueryError(
            "minimum_should_match > 1 over more than 8 clauses that need SQL "
            "evaluation is not supported"
        )
    return " OR ".join(
        "(" + " AND ".join(preds[i] for i in combo) + ")"
        for combo in combinations(range(len(preds)), required)
    )


def disjunction(nodes: list[Node], tie_breaker: float) -> Node:
    """``dis_max`` over nodes; falls back to OR for mixed SQL clauses."""
    nodes = [n for n in nodes if n.pdb != NONE.pdb or n.sql is not None]
    if not nodes:
        return NONE
    if len(nodes) == 1:
        return nodes[0]
    if all(n.is_pdb for n in nodes):
        return Node(
            pdb=f"paradedb.disjunction_max({_array([n.pdb for n in nodes])}, "  # type: ignore[misc]
            f"{float(tie_breaker)})"
        )
    return combine([], [], nodes, [], 1)


def _clause_field(body: Any) -> str:
    """The field a leaf query clause is on, for messages."""
    if not isinstance(body, dict):
        return ""
    if isinstance(body.get("field"), str):
        return body["field"]
    return next((k for k in body if not k.startswith("_") and k != "boost"), "")
