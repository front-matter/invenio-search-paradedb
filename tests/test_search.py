"""Search APIs against a live ParadeDB, with a small fixed corpus."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from opensearch_dsl import Q, Search
from opensearchpy import helpers
from opensearchpy.exceptions import NotFoundError, RequestError
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident

pytestmark = pytest.mark.paradedb

BODY = {
    "settings": {
        "index.query.default_field": ["title", "creators.name", "ident"],
        "analysis": {
            "analyzer": {
                "accent": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "asciifolding"],
                },
                "edge": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "asciifolding", "edgegrams"],
                },
            },
            "filter": {
                "edgegrams": {"type": "edge_ngram", "min_gram": 2, "max_gram": 20}
            },
            "normalizer": {
                "norm": {"type": "custom", "filter": ["lowercase", "asciifolding"]}
            },
        },
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "title": {
                "type": "text",
                "analyzer": "accent",
                "fields": {"keyword": {"type": "keyword"}},
            },
            "name": {"type": "text", "analyzer": "edge", "search_analyzer": "accent"},
            "creators": {"properties": {"name": {"type": "text"}}},
            "ident": {"type": "keyword", "normalizer": "norm"},
            "type": {"type": "keyword"},
            "tags": {"type": "keyword"},
            "views": {"type": "integer"},
            "size": {"type": "double"},
            "created": {"type": "date"},
            "pub": {"type": "boolean"},
            "period": {"type": "date_range"},
            "org": {"type": "nested", "properties": {"id": {"type": "keyword"}}},
        },
    },
}

DOCS: dict[str, dict[str, Any]] = {
    "a": {
        "title": "Deep Learning for Cäts",
        "name": "Müller",
        "creators": [{"name": "Jane Doe"}, {"name": "Max Mustermann"}],
        "ident": "ABC-1",
        "type": "article",
        "tags": ["x", "y"],
        "views": 10,
        "size": 1.5,
        "created": "2020-01-02T10:00:00",
        "pub": True,
        "period": {"gte": "2020", "lte": "2021"},
        "org": [{"id": "cern"}],
    },
    "b": {
        "title": "Cats and dogs",
        "name": "Smith",
        "creators": [{"name": "John Smith"}],
        "ident": "abc-2",
        "type": "dataset",
        "tags": "y",
        "views": 3,
        "size": 0.25,
        "created": "2021-05-02",
        "pub": False,
    },
    "c": {
        "title": "Learning dogs",
        "creators": [{"name": "Jane Roe"}],
        "type": "article",
        "views": 30,
        "created": "2022-05-02",
        "period": {"gte": "2023-01-01"},
    },
    "d": {
        "title": "The history of science",
        "type": "book",
        "views": 0,
        "created": "2019-12-31T23:00:00",
        "pub": True,
    },
}


SORT_FIELDS = [
    *[
        f"{sign}{f}"
        for f in ("views", "created", "type", "size", "tags")
        for sign in "+-"
    ],
    "ident",
    "-pub",  # booleans have no sort column
]


@pytest.fixture(scope="module")
def corpus(paradedb_engine: Engine) -> Iterator[ParadeDBClient]:
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    client = ParadeDBClient(paradedb_engine, schema)
    client.indices.create(index="rec-v1", body=BODY)
    client.indices.put_alias(index="rec-v1", name="rec")
    # the same documents, sorted from typed sort columns
    sorted_body = {
        **BODY,
        "settings": {**BODY["settings"], "index.paradedb.sort_fields": SORT_FIELDS},
    }
    client.indices.create(index="rec-sorted", body=sorted_body)
    for index in ("rec", "rec-sorted"):
        helpers.bulk(
            client,
            [{"_index": index, "_id": i, "_source": d} for i, d in DOCS.items()],
        )
    yield client
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))


def ids(client: ParadeDBClient, query: dict[str, Any], **body: Any) -> list[str]:
    response = client.search(index="rec", body={"query": query, "size": 100, **body})
    return sorted(h["_id"] for h in response["hits"]["hits"])


QUERIES = [
    # term-level
    ({"match_all": {}}, "abcd"),
    ({"match_none": {}}, ""),
    ({"term": {"type": "article"}}, "ac"),
    ({"term": {"type": {"value": "Article"}}}, ""),
    ({"term": {"type": {"value": "Article", "case_insensitive": True}}}, "ac"),
    ({"term": {"ident": "Abc-1"}}, "a"),  # normalizer applies to the query
    ({"term": {"title": "dogs"}}, "bc"),  # text: exact token
    ({"term": {"title.keyword": "Learning dogs"}}, "c"),
    ({"term": {"views": 10}}, "a"),
    ({"term": {"views": "10"}}, "a"),
    ({"term": {"size": 0.25}}, "b"),
    ({"term": {"pub": True}}, "ad"),
    ({"term": {"pub": "false"}}, "b"),
    ({"term": {"created": "2021-05-02"}}, "b"),
    ({"term": {"_id": "c"}}, "c"),
    ({"term": {"_index": "rec-v1"}}, "abcd"),
    ({"terms": {"type": ["book", "dataset"]}}, "bd"),
    ({"terms": {"views": [0, 30, 99]}}, "cd"),
    ({"terms": {"_id": ["a", "d"]}}, "ad"),
    ({"ids": {"values": ["b", "zz"]}}, "b"),
    ({"exists": {"field": "pub"}}, "abd"),
    ({"exists": {"field": "creators"}}, "abc"),  # object
    ({"exists": {"field": "name"}}, "ab"),  # text field
    ({"exists": {"field": "period"}}, "ac"),
    ({"exists": {"field": "nope"}}, ""),
    ({"range": {"views": {"gte": 3, "lt": 30}}}, "ab"),
    ({"range": {"views": {"gt": 2.5, "lte": 10.5}}}, "ab"),
    ({"range": {"size": {"gt": 0.3}}}, "a"),
    ({"range": {"created": {"gte": "2021"}}}, "bc"),
    ({"range": {"created": {"gte": "2020-01-01", "time_zone": "+02:00"}}}, "abcd"),
    ({"range": {"created": {"lt": "2020||/y"}}}, "d"),
    ({"range": {"created": {"lte": "2020||/y"}}}, "ad"),
    ({"range": {"created": {"gte": "now-100y", "lte": "now"}}}, "abcd"),
    ({"range": {"type": {"gte": "b", "lt": "d"}}}, "d"),  # "dataset" > "d"
    ({"range": {"period": {"gte": "2020-06-01", "lte": "2020-07-01"}}}, "a"),
    ({"range": {"period": {"gte": "2030-01-01"}}}, "c"),  # open upper bound
    (
        {
            "range": {
                "period": {
                    "gte": "2020-03-01",
                    "lte": "2020-04-01",
                    "relation": "within",
                }
            }
        },
        "",
    ),
    (
        {
            "range": {
                "period": {
                    "gte": "2020-03-01",
                    "lte": "2020-04-01",
                    "relation": "contains",
                }
            }
        },
        "a",
    ),
    ({"prefix": {"ident": "abc"}}, "ab"),
    ({"prefix": {"title": "lea"}}, "ac"),
    ({"prefix": {"type": {"value": "ART", "case_insensitive": True}}}, "ac"),
    ({"wildcard": {"type": "*ook"}}, "d"),
    ({"wildcard": {"ident": {"value": "abc-?"}}}, "ab"),
    ({"wildcard": {"title": "do*s"}}, "bc"),
    ({"wildcard": {"title": "*"}}, "abcd"),
    ({"regexp": {"type": "art.*|bo+k"}}, "acd"),
    ({"fuzzy": {"type": {"value": "artikle"}}}, "ac"),
    ({"fuzzy": {"title": "histry"}}, "d"),
    # full text
    ({"match": {"title": "cats"}}, "ab"),  # ascii folding: Cäts
    ({"match": {"title": "CATS dogs"}}, "abc"),
    ({"match": {"title": {"query": "learning dogs", "operator": "and"}}}, "c"),
    (
        {"match": {"title": {"query": "deep cats dogs", "minimum_should_match": 2}}},
        "ab",
    ),
    ({"match": {"title": {"query": "lerning", "fuzziness": "AUTO"}}}, "ac"),
    ({"match": {"name": "mul"}}, "a"),  # edge n-grams, search analyzer
    ({"match": {"name": "muller"}}, "a"),
    ({"match": {"type": "article"}}, "ac"),  # keyword: exact
    ({"match_phrase": {"title": "cats and dogs"}}, "b"),
    ({"match_phrase": {"title": "learning cats"}}, ""),
    ({"match_phrase": {"title": {"query": "deep cats", "slop": 2}}}, "a"),
    ({"match_phrase_prefix": {"title": "learning do"}}, "c"),
    ({"match_bool_prefix": {"title": "cats do"}}, "abc"),
    ({"multi_match": {"query": "jane", "fields": ["title", "creators.name"]}}, "ac"),
    (
        {
            "multi_match": {
                "query": "jane dogs",
                "fields": ["title", "creators.name"],
                "type": "most_fields",
            }
        },
        "abc",
    ),
    (
        {
            "multi_match": {
                "query": "jane dogs",
                "fields": ["title", "creators.name"],
                "type": "cross_fields",
                "operator": "and",
            }
        },
        "c",
    ),
    (
        {"multi_match": {"query": "cats and", "fields": ["title"], "type": "phrase"}},
        "b",
    ),
    (
        {"multi_match": {"query": "learn", "fields": ["title"], "type": "bool_prefix"}},
        "ac",
    ),
    ({"multi_match": {"query": "ABC-1", "fields": ["ident", "views"]}}, "a"),  # lenient
    # query_string
    ({"query_string": {"query": "cats"}}, "ab"),
    ({"query_string": {"query": "jane"}}, "ac"),  # default fields
    ({"query_string": {"query": "title:learn*"}}, "ac"),
    ({"query_string": {"query": "learning AND NOT dogs"}}, "a"),
    ({"query_string": {"query": "learning -type:article"}}, "abcd"[0:0]),
    ({"query_string": {"query": "learning dogs", "default_operator": "AND"}}, "c"),
    ({"query_string": {"query": "(cats OR history) AND type:book"}}, "d"),
    ({"query_string": {"query": '"cats and dogs"'}}, "b"),
    ({"query_string": {"query": "views:[5 TO *] AND pub:true"}}, "a"),
    ({"query_string": {"query": "views:{3 TO 30}"}}, "a"),
    ({"query_string": {"query": "created:>=2021-01-01"}}, "bc"),
    ({"query_string": {"query": "_exists_:pub AND NOT pub:false"}}, "ad"),
    ({"query_string": {"query": "ident:abc\\-1"}}, "a"),
    ({"query_string": {"query": "creators:mustermann"}}, "a"),  # object field
    ({"query_string": {"query": "histroy~"}}, "d"),
    ({"query_string": {"query": "type:/b.*/"}}, "d"),
    ({"query_string": {"query": "-type:article"}}, "bd"),
    ({"query_string": {"query": "dogs", "fields": ["creators.name"]}}, ""),
    # compound
    (
        {
            "bool": {
                "must": [{"term": {"type": "article"}}],
                "must_not": [{"term": {"views": 30}}],
            }
        },
        "a",
    ),
    (
        {
            "bool": {
                "filter": [{"term": {"pub": True}}],
                "should": [{"match": {"title": "cats"}}],
            }
        },
        "ad",
    ),
    ({"bool": {"should": [{"term": {"type": "book"}}, {"term": {"tags": "x"}}]}}, "ad"),
    (
        {
            "bool": {
                "should": [
                    {"term": {"type": "article"}},
                    {"term": {"tags": "y"}},
                    {"term": {"pub": True}},
                ],
                "minimum_should_match": 2,
            }
        },
        "a",
    ),
    (
        {
            "bool": {
                "must": [{"term": {"type": "article"}}],
                "should": [{"term": {"tags": "x"}}],
                "minimum_should_match": 1,
            }
        },
        "a",
    ),
    ({"bool": {"must_not": [{"exists": {"field": "pub"}}]}}, "c"),
    (
        {
            "bool": {
                "should": [{"range": {"size": {"gt": 1}}}, {"term": {"type": "book"}}]
            }
        },
        "ad",
    ),  # mixed SQL
    ({"bool": {"must_not": [{"wildcard": {"type": "*e"}}]}}, "bd"),  # SQL in must_not
    ({"bool": {}}, "abcd"),
    (
        {
            "dis_max": {
                "queries": [{"term": {"type": "book"}}, {"match": {"title": "cats"}}]
            }
        },
        "abd",
    ),
    ({"constant_score": {"filter": {"term": {"type": "dataset"}}, "boost": 2}}, "b"),
    (
        {
            "function_score": {
                "query": {"term": {"type": "article"}},
                "functions": [{"weight": 2}],
            }
        },
        "ac",
    ),
    ({"nested": {"path": "org", "query": {"term": {"org.id": "cern"}}}}, "a"),
    (
        {
            "boosting": {
                "positive": {"term": {"type": "article"}},
                "negative": {"term": {"views": 30}},
                "negative_boost": 0.5,
            }
        },
        "ac",
    ),
]


@pytest.mark.parametrize(
    ("query", "expected"), QUERIES, ids=[str(q) for q, _ in QUERIES]
)
def test_query(corpus: ParadeDBClient, query: dict[str, Any], expected: str) -> None:
    assert ids(corpus, query) == sorted(expected)


def test_scores_rank_better_matches_first(corpus: ParadeDBClient) -> None:
    response = corpus.search(
        index="rec",
        body={
            "query": {
                "bool": {
                    "should": [
                        {"match": {"title": {"query": "dogs", "boost": 5}}},
                        {"match": {"title": "cats"}},
                    ]
                }
            }
        },
    )
    hits = response["hits"]["hits"]
    assert hits[0]["_id"] in ("b", "c")
    assert hits[0]["_score"] >= hits[-1]["_score"] > 0
    assert response["hits"]["max_score"] == hits[0]["_score"]


@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("views", "dbac"),
        ([{"views": "desc"}], "cabd"),
        ([{"created": {"order": "asc"}}], "dabc"),
        (["type", {"views": "desc"}], "cadb"),
        ([{"size": {"order": "asc", "missing": "_first"}}], "cdba"),
        ([{"size": {"order": "desc"}}], "abcd"),
        ([{"tags": {"order": "asc"}}], "abcd"),  # min of ["x", "y"] = x
        ([{"tags": {"order": "desc", "mode": "min"}}], "bacd"),
        ([{"pub": "asc"}, "_id"], "badc"),
        (["_id"], "abcd"),
        ([{"nope": {"unmapped_type": "keyword"}}, "_id"], "abcd"),
    ],
)
def test_sort(corpus: ParadeDBClient, sort: Any, expected: str) -> None:
    responses = [
        corpus.search(index=index, body={"query": {"match_all": {}}, "sort": sort})
        for index in ("rec", "rec-sorted")
    ]
    for response in responses:
        assert "".join(h["_id"] for h in response["hits"]["hits"]) == expected
        assert all(h["_score"] is None for h in response["hits"]["hits"])
    # sort columns give the same sort values as the documents' fields
    plain, columns = ([h["sort"] for h in r["hits"]["hits"]] for r in responses)
    assert plain == columns


@pytest.mark.parametrize(
    ("sort", "top_k"),
    [
        ([{"created": "desc"}, {"views": "desc"}], True),
        (["type", {"size": {"order": "asc", "missing": "_first"}}], True),
        ([{"views": {"order": "desc", "mode": "avg"}}], False),  # no column
    ],
)
def test_sort_columns_use_top_k(
    corpus: ParadeDBClient, paradedb_engine: Engine, sort: Any, top_k: bool
) -> None:
    """ParadeDB returns the top hits from the index for sort columns."""
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        if "ORDER BY" in statement and not statement.startswith("EXPLAIN"):
            statements.append(cursor.mogrify(statement, parameters).decode())

    event.listen(paradedb_engine, "before_cursor_execute", capture)
    try:
        corpus.search(index="rec-sorted", body={"sort": sort, "size": 2})
    finally:
        event.remove(paradedb_engine, "before_cursor_execute", capture)
    with paradedb_engine.connect() as conn:
        plan = "\n".join(
            row[0] for row in conn.execute(text("EXPLAIN " + statements[-1]))
        )
    assert ("TopK" in plan) is top_k, plan


def test_sort_errors(corpus: ParadeDBClient) -> None:
    with pytest.raises(RequestError):
        corpus.search(index="rec", body={"sort": ["title"]})  # text field
    with pytest.raises(RequestError):
        corpus.search(index="rec", body={"sort": ["nope"]})  # unmapped


def test_sort_values(corpus: ParadeDBClient) -> None:
    hit = corpus.search(index="rec", body={"sort": ["created", "type"], "size": 1})[
        "hits"
    ]["hits"][0]
    assert hit["_id"] == "d"
    assert hit["sort"] == [1577833200000, "book"]  # dates as epoch millis


def test_pagination_and_search_after(corpus: ParadeDBClient) -> None:
    page = corpus.search(index="rec", body={"sort": ["views"], "from": 1, "size": 2})
    assert [h["_id"] for h in page["hits"]["hits"]] == ["b", "a"]
    assert page["hits"]["total"] == {"value": 4, "relation": "eq"}

    seen: list[str] = []
    after = None
    while True:
        body: dict[str, Any] = {"sort": [{"created": "desc"}, "_id"], "size": 1}
        if after:
            body["search_after"] = after
        hits = corpus.search(index="rec", body=body)["hits"]["hits"]
        if not hits:
            break
        seen.append(hits[0]["_id"])
        after = hits[0]["sort"]
    assert seen == ["c", "b", "a", "d"]

    with pytest.raises(RequestError):
        corpus.search(index="rec", body={"from": 9999, "size": 10})


def test_total_hits(corpus: ParadeDBClient) -> None:
    body = {"query": {"match_all": {}}, "size": 0}
    assert corpus.search(index="rec", body={**body, "track_total_hits": 2})["hits"][
        "total"
    ] == {
        "value": 2,
        "relation": "gte",
    }
    assert (
        corpus.search(index="rec", body={**body, "track_total_hits": True})["hits"][
            "total"
        ]["value"]
        == 4
    )
    assert (
        "total"
        not in corpus.search(index="rec", body={**body, "track_total_hits": False})[
            "hits"
        ]
    )
    assert (
        corpus.count(index="rec", body={"query": {"term": {"type": "article"}}})[
            "count"
        ]
        == 2
    )
    assert corpus.count(index="rec")["count"] == 4


def test_source_and_version(corpus: ParadeDBClient) -> None:
    response = corpus.search(
        index="rec",
        body={
            "query": {"ids": {"values": ["a"]}},
            "_source": ["title"],
            "version": True,
        },
    )
    hit = response["hits"]["hits"][0]
    assert hit["_source"] == {"title": "Deep Learning for Cäts"}
    assert hit["_version"] == 1
    hit = corpus.search(
        index="rec", body={"query": {"ids": {"values": ["a"]}}}, _source=False
    )["hits"]["hits"][0]
    assert "_source" not in hit


def test_min_score_and_post_filter(corpus: ParadeDBClient) -> None:
    body = {
        "query": {"match": {"title": "cats dogs"}},
        "post_filter": {"term": {"type": "article"}},
    }
    assert sorted(
        h["_id"] for h in corpus.search(index="rec", body=body)["hits"]["hits"]
    ) == ["a", "c"]
    scores = [
        h["_score"]
        for h in corpus.search(index="rec", body={"query": body["query"]})["hits"][
            "hits"
        ]
    ]
    high = corpus.search(
        index="rec", body={"query": body["query"], "min_score": max(scores)}
    )
    assert len(high["hits"]["hits"]) < len(scores)


def test_q_parameter(corpus: ParadeDBClient) -> None:
    response = corpus.search(index="rec", q="type:book")
    assert [h["_id"] for h in response["hits"]["hits"]] == ["d"]


def test_dsl_search_and_scan(corpus: ParadeDBClient) -> None:
    s = (
        Search(using=corpus, index="rec")
        .query(Q("match", title="dogs"))
        .filter("term", type="article")
    )
    assert [h.meta.id for h in s.execute()] == ["c"]
    assert s.count() == 1
    assert sorted(
        h.meta.id for h in Search(using=corpus, index="rec").params(size=1).scan()
    ) == list("abcd")
    preserved = [
        h.meta.id
        for h in Search(using=corpus, index="rec")
        .sort("views")
        .params(preserve_order=True, size=3)
        .scan()
    ]
    assert preserved == list("dbac")


def test_scroll_api(corpus: ParadeDBClient) -> None:
    first = corpus.search(index="rec", body={"sort": ["_doc"], "size": 3}, scroll="1m")
    scroll_id = first["_scroll_id"]
    second = corpus.scroll(body={"scroll_id": scroll_id, "scroll": "1m"})
    third = corpus.scroll(scroll_id=scroll_id, scroll="1m")
    got = [h["_id"] for r in (first, second, third) for h in r["hits"]["hits"]]
    assert sorted(got) == list("abcd")
    assert third["hits"]["hits"] == []
    assert corpus.clear_scroll(scroll_id=scroll_id)["num_freed"] == 1
    with pytest.raises(NotFoundError):
        corpus.scroll(scroll_id=scroll_id, scroll="1m")


def test_strict_mode(corpus: ParadeDBClient) -> None:
    with pytest.raises(RequestError):
        corpus.search(
            index="rec", body={"query": {"geo_distance": {"distance": "1km"}}}
        )
    with pytest.raises(RequestError):
        corpus.search(index="rec", body={"query": {"term": {"views": "many"}}})
    with pytest.raises(RequestError):
        corpus.search(
            index="rec", body={"query": {"query_string": {"query": "title:(x"}}}
        )
    with pytest.raises(RequestError):
        corpus.search(index="rec", body={"collapse": {"field": "type"}})


def test_missing_index(corpus: ParadeDBClient) -> None:
    with pytest.raises(NotFoundError):
        corpus.search(index="nope", body={})


def test_multi_index_search_and_alias_filter(client: ParadeDBClient) -> None:
    client.indices.create(index="r-1", body=BODY)
    client.indices.create(
        index="r-2",
        body={
            "mappings": {
                "properties": {
                    "title": {"type": "text"},
                    "type": {"type": "keyword"},
                    "views": {"type": "long"},
                }
            }
        },
    )
    client.index(index="r-1", id="x", body={"title": "dogs", "type": "a", "views": 1})
    client.index(
        index="r-2", id="x", body={"title": "dogs and dogs", "type": "b", "views": 2}
    )
    client.index(index="r-2", id="y", body={"title": "cats", "type": "b", "views": 3})
    response = client.search(index="r-*", body={"query": {"match": {"title": "dogs"}}})
    assert sorted((h["_index"], h["_id"]) for h in response["hits"]["hits"]) == [
        ("r-1", "x"),
        ("r-2", "x"),
    ]
    response = client.search(index="r-1,r-2", body={"sort": [{"views": "desc"}]})
    assert [h["_index"] + "/" + h["_id"] for h in response["hits"]["hits"]] == [
        "r-2/y",
        "r-2/x",
        "r-1/x",
    ]

    client.indices.put_alias(
        index="r-*", name="only-b", body={"filter": {"term": {"type": "b"}}}
    )
    response = client.search(index="only-b", body={})
    assert sorted(h["_id"] for h in response["hits"]["hits"]) == ["x", "y"]
    assert {h["_index"] for h in response["hits"]["hits"]} == {"r-2"}

    deleted = client.delete_by_query(
        index="r-*", body={"query": {"match": {"title": "dogs"}}}
    )
    assert deleted["deleted"] == 2
    assert client.count(index="r-*")["count"] == 1


def test_sort_on_field_mapped_in_some_indices(client: ParadeDBClient) -> None:
    """Like OpenSearch, indices without the field don't fail the search.

    RDM's record alias spans the mapping versions v2-v7, and only the newest
    maps stats.* (the "Most viewed" sort).
    """
    client.indices.create(
        index="old", body={"mappings": {"properties": {"t": {"type": "keyword"}}}}
    )
    client.indices.create(
        index="new",
        body={
            "mappings": {
                "properties": {"t": {"type": "keyword"}, "views": {"type": "long"}}
            }
        },
    )
    client.indices.put_alias(index="old,new", name="all")
    client.index(index="new", id="a", body={"t": "x", "views": 1})
    client.index(index="new", id="b", body={"t": "x", "views": 5})
    client.index(index="old", id="c", body={"t": "x"})
    hits = client.search(index="all", body={"sort": [{"views": "desc"}]})["hits"][
        "hits"
    ]
    assert [h["_id"] for h in hits] == ["b", "a", "c"]
    with pytest.raises(RequestError):  # mapped nowhere
        client.search(index="all", body={"sort": [{"nope": "desc"}]})


def test_alias_with_empty_indices(client: ParadeDBClient) -> None:
    """Empty indices behind an alias are skipped, as RDM's v2-v7 records alias."""
    mapping = {"mappings": {"properties": {"t": {"type": "keyword"}}}}
    for name in ("e-1", "e-2", "e-3"):
        client.indices.create(index=name, body=mapping)
    client.indices.put_alias(index="e-*", name="e")
    body = {"aggs": {"t": {"terms": {"field": "t"}}}}

    empty = client.search(index="e", body=body)
    assert empty["hits"]["total"]["value"] == 0
    assert empty["aggregations"]["t"]["buckets"] == []

    client.index(index="e-3", id="a", body={"t": "x"}, refresh=True)
    client.index(index="e-3", id="b", body={"t": "y"}, refresh=True)
    client.index(index="e-3", id="c", body={"t": "x"}, refresh=True)
    response = client.search(index="e", body=body)
    assert {h["_index"] for h in response["hits"]["hits"]} == {"e-3"}
    assert response["aggregations"]["t"]["buckets"] == [
        {"key": "x", "doc_count": 2},
        {"key": "y", "doc_count": 1},
    ]


def test_unsorted_scan_in_index_order(client: ParadeDBClient) -> None:
    """Like OpenSearch, unsorted scans return documents in index order.

    Not in id order: InvenioRDM reads a record's versions with an unsorted
    scan and expects them in the order they were written.
    """
    client.indices.create(
        index="w", body={"mappings": {"properties": {"n": {"type": "keyword"}}}}
    )
    for doc_id in ("z", "a", "m"):
        client.index(index="w", id=doc_id, body={"n": doc_id})
    scanned = [h["_id"] for h in helpers.scan(client, index="w", size=1)]
    assert scanned == ["z", "a", "m"]

    client.index(index="w", id="z", body={"n": "z2"})  # rewritten: now last
    page = client.search(index="w", body={"sort": ["_doc"], "size": 2}, scroll="1m")
    ids = [h["_id"] for h in page["hits"]["hits"]]
    while page["hits"]["hits"]:
        page = client.scroll(scroll_id=page["_scroll_id"], scroll="1m")
        ids += [h["_id"] for h in page["hits"]["hits"]]
    assert ids == ["a", "m", "z"]

    hit = client.search(index="w", body={"sort": ["_doc"], "size": 1})["hits"]["hits"]
    assert hit[0]["sort"][0] == 0 and isinstance(hit[0]["sort"][1], int)
    with pytest.raises(RequestError):  # a scroll position by id (before 0.3.1)
        client.search(index="w", body={"sort": ["_doc"], "search_after": [0, "a"]})
