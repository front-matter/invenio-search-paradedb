"""Unit tests of the query compiler and the query_string translation."""

from datetime import UTC, datetime
from typing import Any

import pytest

from invenio_search_paradedb.analysis import Tokenizer
from invenio_search_paradedb.exceptions import UnsupportedQueryError
from invenio_search_paradedb.lucene import query_string_to_dsl
from invenio_search_paradedb.mapping import translate
from invenio_search_paradedb.query import (
    ALL,
    NONE,
    Node,
    Params,
    QueryCompiler,
    combine,
    fuzziness,
    minimum_should_match,
    simple_tokens,
    tokenizer_json,
    wildcard_to_regex,
)

LAYOUT = translate(
    {
        "settings": {"index.query.default_field": ["title", "ident"]},
        "mappings": {
            "properties": {
                "title": {"type": "text"},
                "ident": {"type": "keyword"},
                "views": {"type": "integer"},
                "meta": {
                    "properties": {"a": {"type": "text"}, "b": {"type": "keyword"}}
                },
            }
        },
    }
)


@pytest.mark.parametrize(
    ("spec", "clauses", "expected"),
    [
        (None, 3, 0),
        (2, 3, 2),
        (5, 3, 3),
        (-1, 3, 2),
        ("75%", 4, 3),
        ("-25%", 4, 3),
        ("0<1", 0, 0),
        ("0<1", 3, 1),
        ("2<-1", 2, 2),
        ("2<-1", 5, 4),
        ("3<90%", 10, 9),
        ("2<-25% 9<-3", 10, 7),
        ("2<-25% 9<-3", 5, 4),
    ],
)
def test_minimum_should_match(spec: Any, clauses: int, expected: int) -> None:
    assert minimum_should_match(spec, clauses) == expected


@pytest.mark.parametrize(
    ("spec", "term", "expected"),
    [
        (None, "abc", None),
        ("AUTO", "ab", 0),
        ("AUTO", "abcd", 1),
        ("AUTO", "abcdefg", 2),
        ("AUTO:4,8", "abcde", 1),
        (1, "x", 1),
        ("5", "x", 2),
    ],
)
def test_fuzziness(spec: Any, term: str, expected: int | None) -> None:
    assert fuzziness(spec, term) == expected


@pytest.mark.parametrize(
    ("pattern", "regex"),
    [("a*b?", "^a.*b.$"), ("10\\*", "^10\\*$"), ("x.y", "^x\\.y$")],
)
def test_wildcard_to_regex(pattern: str, regex: str) -> None:
    assert wildcard_to_regex(pattern) == regex


def test_tokenizer_json() -> None:
    tok = Tokenizer.build("unicode_words", ascii_folding=True, lowercase=True)
    assert tokenizer_json(tok) == {
        "type": "unicode_words",
        "remove_emojis": False,
        "ascii_folding": True,
        "lowercase": True,
    }
    assert tokenizer_json(Tokenizer.build("edge_ngram", 2, 20))["min_gram"] == 2
    assert tokenizer_json(Tokenizer.build("simple")) == {"type": "default"}


def test_simple_tokens() -> None:
    tok = Tokenizer.build("unicode_words", ascii_folding=True)
    assert simple_tokens("Müller-Lüdenscheidt, Café!", tok) == [
        "muller",
        "ludenscheidt",
        "cafe",
    ]


def test_combine_simplifies() -> None:
    term = Node(pdb="paradedb.term('f', 'x')")
    assert combine([term], [], [], [], 0) == term
    assert combine([], [], [term], [], 1) == term
    only_not = combine([], [], [], [term], 0)
    assert only_not.pdb.startswith(f"paradedb.boolean(must => ARRAY[{ALL.pdb}]")
    assert only_not.pred == f"({ALL.pred}) AND (NOT ((t.id @@@ {term.pdb})))"
    assert combine([], [], [], [], 0) == ALL


def test_combine_mixed_should_uses_sql() -> None:
    term = Node(pdb="paradedb.term('f', 'x')")
    sql = Node(sql="t.x > 1")
    node = combine([], [], [term, sql], [], 1)
    assert "OR" in node.sql
    node = combine([], [], [term, sql, term], [], 2)
    assert node.sql.count(" AND ") == 3  # combinations of two


def _compiler() -> QueryCompiler:
    return QueryCompiler(LAYOUT, Params(), "idx", datetime.now(UTC), strict=True)


def test_unmapped_fields_match_nothing() -> None:
    compiler = _compiler()
    assert compiler.compile({"term": {"nope": "x"}}) == NONE
    assert compiler.compile({"match": {"nope": "x"}}) == NONE
    assert compiler.compile({"exists": {"field": "nope"}}) == NONE


def test_unsupported_queries() -> None:
    with pytest.raises(UnsupportedQueryError):
        _compiler().compile({"geo_distance": {"distance": "1km"}})
    lenient = QueryCompiler(LAYOUT, Params(), "idx", datetime.now(UTC), strict=False)
    assert lenient.compile({"script": {}}) == ALL


def test_term_on_number_with_text_fails() -> None:
    with pytest.raises(UnsupportedQueryError):
        _compiler().compile({"term": {"views": "many"}})


def test_expand_fields() -> None:
    compiler = _compiler()
    assert [s.path for s, _ in compiler.expand_fields(None)] == ["title", "ident"]
    assert [(s.path, b) for s, b in compiler.expand_fields(["meta.*^2"])] == [
        ("meta.a", 2.0),
        ("meta.b", 2.0),
    ]
    assert [s.path for s, _ in compiler.expand_fields(["meta"], explicit=True)] == [
        "meta.a",
        "meta.b",
    ]


def _qs(query: str, **opts: Any) -> dict:
    compiler = _compiler()
    return query_string_to_dsl(
        {"query": query, **opts},
        compiler.expand_fields(opts.get("fields")),
        lambda name: compiler.expand_fields([name], explicit=True),
    )


def test_qs_unfielded_term_uses_default_fields() -> None:
    assert _qs("cats") == {
        "dis_max": {
            "queries": [
                {"match": {"title": {"query": "cats", "boost": 1.0, "lenient": True}}},
                {"match": {"ident": {"query": "cats", "boost": 1.0, "lenient": True}}},
            ],
            "tie_breaker": 0.0,
        }
    }


def test_qs_operators() -> None:
    dsl = _qs("title:a AND -ident:b")
    assert set(dsl["bool"]) == {"must", "must_not"}
    assert _qs("+title:a -ident:b title:c")["bool"].keys() == {
        "must",
        "should",
        "must_not",
    }
    assert _qs("title:a title:b", default_operator="AND")["bool"].keys() == {"must"}
    assert _qs("title:a title:b")["bool"].keys() == {"should"}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            'title:"a b"~2',
            {"match_phrase": {"title": {"query": "a b", "slop": 2, "boost": 1.0}}},
        ),
        ("views:[1 TO 5}", {"range": {"views": {"gte": "1", "lt": "5", "boost": 1.0}}}),
        ("views:>=3", {"range": {"views": {"gte": "3", "boost": 1.0}}}),
        ("views:[* TO 5]", {"range": {"views": {"lte": "5", "boost": 1.0}}}),
        ("ident:ab*", {"wildcard": {"ident": {"value": "ab*", "boost": 1.0}}}),
        ("ident:/a.c/", {"regexp": {"ident": {"value": "a.c", "boost": 1.0}}}),
        ("_exists_:meta", {"exists": {"field": "meta"}}),
        ("ident:*", {"exists": {"field": "ident"}}),
        (
            "ident:a\\:b",
            {"match": {"ident": {"query": "a:b", "boost": 1.0, "lenient": False}}},
        ),
        (
            "title:cats~1",
            {
                "match": {
                    "title": {
                        "query": "cats",
                        "boost": 1.0,
                        "lenient": False,
                        "fuzziness": 1,
                    }
                }
            },
        ),
        (
            "title:x^3",
            {
                "bool": {
                    "must": [
                        {
                            "match": {
                                "title": {"query": "x", "boost": 1.0, "lenient": False}
                            }
                        }
                    ],
                    "boost": 3.0,
                }
            },
        ),
    ],
)
def test_qs_leaves(query: str, expected: dict) -> None:
    assert _qs(query) == expected


def test_qs_object_field_expands() -> None:
    dsl = _qs("meta:x")
    assert [list(q["match"])[0] for q in dsl["dis_max"]["queries"]] == [
        "meta.a",
        "meta.b",
    ]


@pytest.mark.parametrize(
    "query", ["title:(unbalanced", "id:test!", "10.1234/abcd", "a]b"]
)
def test_qs_syntax_error(query: str) -> None:
    # like Lucene's classic parser in OpenSearch
    with pytest.raises(UnsupportedQueryError):
        _qs(query)


def test_qs_escaped_syntax_characters() -> None:
    assert _qs(r"ident:10.1234\/abcd")["match"]["ident"]["query"] == "10.1234/abcd"
    assert _qs(r"ident:test\!")["match"]["ident"]["query"] == "test!"


def test_qs_negation_only() -> None:
    assert _qs("-title:x")["bool"]["must"] == [{"match_all": {}}]


def test_qs_not_operator_inside_word() -> None:
    """Lucene reads an unescaped ``!`` as NOT: ``a!b`` is ``a NOT b``.

    The field prefix applies to the first term; the negated term searches the
    default fields. invenio-rdm-records' advanced search tests send
    ``metadata.title:romans!%20sto.ry``.
    """
    dsl = _qs("ident:abc!def")
    must, must_not = dsl["bool"]["must"], dsl["bool"]["must_not"]
    assert must == [_qs("ident:abc")]
    assert must_not == [_qs("def")]
    assert _qs("!def") == {"bool": {"must_not": [_qs("def")]}}
