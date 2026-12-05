"""Translate ``query_string`` (Lucene syntax) to the OpenSearch query DSL.

The query is parsed with luqum (as invenio-records-resources does) and turned
into ``bool``/``match``/``match_phrase``/``range``/``wildcard``/… clauses,
which :class:`~invenio_search_paradedb.query.QueryCompiler` then compiles.

Unfielded terms are searched in the given fields (``fields``,
``default_field``, ``index.query.default_field`` or all text and keyword
fields), combined with ``dis_max`` like OpenSearch's ``best_fields``.
"""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from luqum import tree
from luqum.exceptions import ParseError
from luqum.parser import parser

from .exceptions import UnsupportedQueryError
from .mapping import FieldSpec, Kind

Fields = list[tuple[FieldSpec, float]]

_WILDCARD = re.compile(r"(?<!\\)[*?]")
_ESCAPE = re.compile(r"\\(.)")
# luqum reads "a!b" and "a/b" as words. In Lucene's classic query parser
# (OpenSearch) an unescaped "!" is the NOT operator, so "a!b" means "a NOT b"
# and "test!" is a syntax error; an unescaped "/" starts a regular expression,
# so "10.1234/abcd" is a syntax error too.
_NOT_IN_WORD = re.compile(r"(?<!\\)!")
_INVALID_IN_WORD = re.compile(r"(?<!\\)/")


def unescape(value: str) -> str:
    """Remove Lucene backslash escapes."""
    return _ESCAPE.sub(r"\1", value)


class _Translator:
    def __init__(
        self,
        body: dict[str, Any],
        default_fields: Fields,
        expand: Callable[[str], Fields],
    ) -> None:
        self.body = body
        self.default_fields = default_fields
        self.expand = expand
        self.default_and = str(body.get("default_operator", "or")).lower() == "and"
        self.tie_breaker = float(body.get("tie_breaker", 0.0))
        self.phrase_slop = int(body.get("phrase_slop", 0))
        self.fuzziness = body.get("fuzziness", "AUTO")
        self.lenient = bool(body.get("lenient", False))

    # -- per-field leaves --------------------------------------------------

    def leaf(
        self,
        fields: Fields,
        make: Callable[[FieldSpec, float], dict[str, Any] | None],
        explicit: bool,
    ) -> dict[str, Any]:
        clauses = [c for spec, boost in fields if (c := make(spec, boost)) is not None]
        if not clauses:
            return {"match_none": {}}
        if len(clauses) == 1:
            return clauses[0]
        return {"dis_max": {"queries": clauses, "tie_breaker": self.tie_breaker}}

    def _word_with_not(
        self,
        value: str,
        bang: re.Match[str],
        fields: Fields,
        explicit: bool,
        fuzzy: Any,
    ) -> dict:
        """``a!b``: ``a`` (in the word's fields) and NOT ``b`` (default fields).

        As in Lucene's query parser, the field prefix applies to the first
        term only; a ``!`` with nothing after it is a syntax error.
        """
        before, after = value[: bang.start()], value[bang.end() :]
        if not after:
            raise UnsupportedQueryError(
                f"Failed to parse query: nothing after the NOT operator in [{value}]"
            )
        negated = self.word(after, self.default_fields, False)
        if not before:
            return {"bool": {"must_not": [negated]}}
        positive = self.word(before, fields, explicit, fuzzy)
        return {"bool": {"must": [positive], "must_not": [negated]}}

    def word(
        self, value: str, fields: Fields, explicit: bool, fuzzy: Any = None
    ) -> dict:
        if (bang := _NOT_IN_WORD.search(value)) is not None:
            return self._word_with_not(value, bang, fields, explicit, fuzzy)
        if _INVALID_IN_WORD.search(value):
            raise UnsupportedQueryError(
                f"Failed to parse query: unescaped syntax character in [{value}]"
            )
        if value == "*":
            return self.leaf(
                fields, lambda s, b: {"exists": {"field": s.path}}, explicit
            )
        if _WILDCARD.search(value):

            def make(spec: FieldSpec, boost: float) -> dict[str, Any] | None:
                if spec.kind not in (Kind.TEXT, Kind.KEYWORD):
                    return None
                return {"wildcard": {spec.path: {"value": value, "boost": boost}}}

            return self.leaf(fields, make, explicit)
        text = unescape(value)
        lenient = self.lenient or not explicit or len(fields) > 1

        def make_match(spec: FieldSpec, boost: float) -> dict[str, Any] | None:
            opts: dict[str, Any] = {"query": text, "boost": boost, "lenient": lenient}
            if fuzzy is not None and spec.kind is Kind.TEXT:
                opts["fuzziness"] = fuzzy
            elif fuzzy is not None and spec.kind is Kind.KEYWORD:
                return {
                    "fuzzy": {
                        spec.path: {"value": text, "fuzziness": fuzzy, "boost": boost}
                    }
                }
            return {"match": {spec.path: opts}}

        return self.leaf(fields, make_match, explicit)

    def phrase(self, value: str, fields: Fields, explicit: bool, slop: int) -> dict:
        text = unescape(value[1:-1])
        return self.leaf(
            fields,
            lambda s, b: {
                "match_phrase": {s.path: {"query": text, "slop": slop, "boost": b}}
            },
            explicit,
        )

    def range_(
        self,
        low: str | None,
        high: str | None,
        inc_low: bool,
        inc_high: bool,
        fields: Fields,
        explicit: bool,
    ) -> dict:
        bounds: dict[str, Any] = {}
        if low not in (None, "*"):
            bounds["gte" if inc_low else "gt"] = unescape(low)  # type: ignore[arg-type]
        if high not in (None, "*"):
            bounds["lte" if inc_high else "lt"] = unescape(high)  # type: ignore[arg-type]
        return self.leaf(
            fields, lambda s, b: {"range": {s.path: {**bounds, "boost": b}}}, explicit
        )

    # -- tree walk -----------------------------------------------------------

    def visit(self, node: tree.Item, fields: Fields, explicit: bool) -> dict[str, Any]:
        match node:
            case tree.SearchField():
                name = unescape(node.name)
                if name == "_exists_":
                    target = unescape(str(node.expr).strip('"'))
                    return {"exists": {"field": target}}
                return self.visit(node.expr, self.expand(name), True)
            case tree.Group() | tree.FieldGroup():
                return self.visit(node.expr, fields, explicit)
            case tree.Word():
                return self.word(node.value, fields, explicit)
            case tree.Phrase():
                return self.phrase(node.value, fields, explicit, self.phrase_slop)
            case tree.Proximity():
                slop = int(node.degree) if node.degree is not None else 1
                if isinstance(node.term, tree.Phrase):
                    return self.phrase(node.term.value, fields, explicit, slop)
                return self.visit(node.term, fields, explicit)
            case tree.Fuzzy():
                degree = node.degree
                fuzzy: Any = (
                    "AUTO"
                    if degree is None or Decimal(degree) < 1
                    else int(Decimal(degree))
                )
                return self.word(node.term.value, fields, explicit, fuzzy)
            case tree.Regex():
                pattern = node.value[1:-1]
                return self.leaf(
                    fields,
                    lambda s, b: {"regexp": {s.path: {"value": pattern, "boost": b}}},
                    explicit,
                )
            case tree.Range():
                return self.range_(
                    str(node.low),
                    str(node.high),
                    node.include_low,
                    node.include_high,
                    fields,
                    explicit,
                )
            case tree.From():
                return self.range_(
                    str(node.a), None, node.include, False, fields, explicit
                )
            case tree.To():
                return self.range_(
                    None, str(node.a), False, node.include, fields, explicit
                )
            case tree.Boost():
                inner = self.visit(node.expr, fields, explicit)
                return {"bool": {"must": [inner], "boost": float(node.force)}}
            case tree.Not() | tree.Prohibit():
                inner = self.visit(node.a, fields, explicit)
                return {"bool": {"must_not": [inner]}}
            case tree.Plus():
                return self.visit(node.a, fields, explicit)
            case tree.AndOperation() | tree.OrOperation() | tree.UnknownOperation():
                return self.operation(node, fields, explicit)
        raise UnsupportedQueryError(f"unsupported query_string syntax: {node}")

    def operation(
        self, node: tree.BaseOperation, fields: Fields, explicit: bool
    ) -> dict:
        is_and = isinstance(node, tree.AndOperation) or (
            isinstance(node, tree.UnknownOperation) and self.default_and
        )
        must: list[dict] = []
        should: list[dict] = []
        must_not: list[dict] = []
        for child in node.children:
            if isinstance(child, (tree.Not, tree.Prohibit)):
                must_not.append(self.visit(child.a, fields, explicit))
            elif isinstance(child, tree.Plus):
                must.append(self.visit(child.a, fields, explicit))
            elif is_and:
                must.append(self.visit(child, fields, explicit))
            else:
                should.append(self.visit(child, fields, explicit))
        query: dict[str, Any] = {}
        if must:
            query["must"] = must
        if should:
            query["should"] = should
        if must_not:
            query["must_not"] = must_not
        if not must and not should:
            query["must"] = [{"match_all": {}}]
        return {"bool": query}


def query_string_to_dsl(
    body: dict[str, Any],
    default_fields: Fields,
    expand: Callable[[str], Fields],
) -> dict[str, Any]:
    """Translate a ``query_string`` query body to query DSL.

    :param default_fields: Fields for unfielded terms.
    :param expand: Resolves a field name or pattern to fields.
    :raises UnsupportedQueryError: on a syntax error (HTTP 400).
    """
    text = str(body.get("query", "")).strip()
    if not text:
        return {"match_none": {}}
    try:
        ast = parser.parse(text)
    except ParseError as exc:
        raise UnsupportedQueryError(f"Failed to parse query [{text}]: {exc}") from exc
    translator = _Translator(body, default_fields, expand)
    if isinstance(ast, (tree.Not, tree.Prohibit)):
        return {
            "bool": {
                "must": [{"match_all": {}}],
                "must_not": [translator.visit(ast.a, default_fields, False)],
            }
        }
    return translator.visit(ast, default_fields, False)
