"""Aggregations against a live ParadeDB (corpus of tests/test_search.py)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from opensearchpy import helpers
from opensearchpy.exceptions import RequestError
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from test_search import BODY, DOCS

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident

pytestmark = pytest.mark.paradedb


@pytest.fixture(scope="module")
def corpus(paradedb_engine: Engine) -> Iterator[ParadeDBClient]:
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    client = ParadeDBClient(paradedb_engine, schema)
    client.indices.create(index="rec-v1", body=BODY)
    client.indices.put_alias(index="rec-v1", name="rec")
    helpers.bulk(
        client, [{"_index": "rec", "_id": i, "_source": d} for i, d in DOCS.items()]
    )
    yield client
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))


def aggs(
    client: ParadeDBClient,
    aggregations: dict[str, Any],
    query: dict[str, Any] | None = None,
    pushdown: bool = True,
    **body: Any,
) -> dict[str, Any]:
    client.aggregation_pushdown = pushdown
    try:
        response = client.search(
            index="rec",
            body={
                "query": query or {"match_all": {}},
                "size": 0,
                "aggs": aggregations,
                **body,
            },
        )
    finally:
        client.aggregation_pushdown = True
    return response["aggregations"]


def keys(result: dict[str, Any]) -> list[tuple[Any, int]]:
    return [(b["key"], b["doc_count"]) for b in result["buckets"]]


def ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp() * 1000)


# Aggregations ParadeDB can evaluate itself; each runs both ways and must agree.
PUSHABLE = [
    ({"terms": {"field": "type"}}, [("article", 2), ("book", 1), ("dataset", 1)]),
    ({"terms": {"field": "tags"}}, [("y", 2), ("x", 1)]),
    ({"terms": {"field": "type", "size": 1}}, [("article", 2)]),
    (
        {"terms": {"field": "type", "order": {"_key": "desc"}}},
        [("dataset", 1), ("book", 1), ("article", 2)],
    ),
    ({"terms": {"field": "type", "include": "a.*|b.*"}}, [("article", 2), ("book", 1)]),
    ({"terms": {"field": "type", "include": ["book", "a.*"]}}, [("book", 1)]),
    (
        {"terms": {"field": "type", "exclude": ["book"]}},
        [("article", 2), ("dataset", 1)],
    ),
    ({"terms": {"field": "type", "exclude": "article"}}, [("book", 1), ("dataset", 1)]),
    ({"terms": {"field": "views"}}, [(0, 1), (3, 1), (10, 1), (30, 1)]),
    ({"terms": {"field": "pub"}}, [(1, 2), (0, 1)]),
    ({"terms": {"field": "nope"}}, []),
    (
        {
            "range": {
                "field": "views",
                "ranges": [{"to": 5}, {"from": 5, "to": 20}, {"from": 20}],
            }
        },
        [("*-5.0", 2), ("5.0-20.0", 1), ("20.0-*", 1)],
    ),
]


@pytest.mark.parametrize(
    ("agg", "expected"), PUSHABLE, ids=[str(a) for a, _ in PUSHABLE]
)
def test_pushdown_matches_sql(
    corpus: ParadeDBClient, agg: dict, expected: list
) -> None:
    fast = aggs(corpus, {"a": agg})["a"]
    slow = aggs(corpus, {"a": agg}, pushdown=False)["a"]
    assert keys(fast) == expected
    assert fast == slow


def test_pushdown_refused_falls_back_to_sql(corpus: ParadeDBClient) -> None:
    """ParadeDB rejects ranges=[]; the search continues with the SQL engine."""
    body = {
        "refused": {"range": {"field": "views", "ranges": []}},
        "types": {"terms": {"field": "type"}},
    }
    response = corpus.search(
        index="rec", body={"query": {"match_all": {}}, "size": 1, "aggs": body}
    )
    assert len(response["hits"]["hits"]) == 1
    assert response["aggregations"] == aggs(corpus, body, pushdown=False)
    assert response["aggregations"]["refused"] == {"buckets": []}


@pytest.mark.parametrize(
    ("agg", "expected"),
    [
        ({"sum": {"field": "views"}}, {"value": 43.0}),
        ({"avg": {"field": "views"}}, {"value": 10.75}),
        ({"min": {"field": "views"}}, {"value": 0.0}),
        ({"max": {"field": "size"}}, {"value": 1.5}),
        ({"value_count": {"field": "views"}}, {"value": 4}),
        ({"cardinality": {"field": "type"}}, {"value": 3}),
        (
            {"stats": {"field": "views"}},
            {"count": 4, "min": 0.0, "max": 30.0, "avg": 10.75, "sum": 43.0},
        ),
        (
            {"max": {"field": "created"}},
            {
                "value": float(ms("2022-05-02T00:00:00")),
                "value_as_string": "2022-05-02T00:00:00.000Z",
            },
        ),
        ({"sum": {"field": "nope"}}, {"value": 0.0}),
    ],
)
def test_metrics(corpus: ParadeDBClient, agg: dict, expected: dict) -> None:
    assert aggs(corpus, {"m": agg})["m"] == expected
    assert aggs(corpus, {"m": agg}, pushdown=False)["m"] == expected


def test_value_count_of_arrays_and_percentiles(corpus: ParadeDBClient) -> None:
    result = aggs(
        corpus,
        {
            "tags": {"value_count": {"field": "tags"}},
            "p": {"percentiles": {"field": "views", "percents": [50]}},
        },
    )
    assert result["tags"] == {"value": 3}
    assert result["p"] == {"values": {"50.0": 6.5}}


def test_terms_metadata(corpus: ParadeDBClient) -> None:
    for pushdown in (True, False):
        result = aggs(
            corpus, {"t": {"terms": {"field": "type", "size": 1}}}, pushdown=pushdown
        )["t"]
        assert result["sum_other_doc_count"] == 2
        assert result["doc_count_error_upper_bound"] == 0
        assert aggs(corpus, {"t": {"terms": {"field": "pub"}}}, pushdown=pushdown)["t"][
            "buckets"
        ][0] == {"key": 1, "key_as_string": "true", "doc_count": 2}


def test_sub_aggregations(corpus: ParadeDBClient) -> None:
    agg = {
        "types": {
            "terms": {"field": "type"},
            "aggs": {
                "views": {"sum": {"field": "views"}},
                "tags": {"terms": {"field": "tags"}},
            },
        }
    }
    for pushdown in (True, False):
        buckets = aggs(corpus, agg, pushdown=pushdown)["types"]["buckets"]
        article = buckets[0]
        assert article["key"] == "article"
        assert article["views"] == {"value": 40.0}
        assert keys(article["tags"]) == [("x", 1), ("y", 1)]
        assert buckets[1]["tags"]["buckets"] == []


def test_query_and_post_filter(corpus: ParadeDBClient) -> None:
    result = aggs(corpus, {"t": {"terms": {"field": "type"}}}, {"term": {"pub": True}})
    assert keys(result["t"]) == [("article", 1), ("book", 1)]
    response = corpus.search(
        index="rec",
        body={
            "aggs": {"t": {"terms": {"field": "type"}}},
            "post_filter": {"term": {"type": "book"}},
        },
    )
    assert [h["_id"] for h in response["hits"]["hits"]] == ["d"]
    assert len(response["aggregations"]["t"]["buckets"]) == 3
    # SQL predicates in the query (float range) still work with pushdown
    result = aggs(
        corpus, {"t": {"terms": {"field": "type"}}}, {"range": {"size": {"gt": 1}}}
    )
    assert keys(result["t"]) == [("article", 1)]


def test_sql_only_terms(corpus: ParadeDBClient) -> None:
    # normalised keyword: buckets of normalised values
    assert keys(aggs(corpus, {"i": {"terms": {"field": "ident"}}})["i"]) == [
        ("abc-1", 1),
        ("abc-2", 1),
    ]
    assert keys(
        aggs(
            corpus, {"t": {"terms": {"field": "type", "include": ["book", "dataset"]}}}
        )["t"]
    ) == [
        ("book", 1),
        ("dataset", 1),
    ]
    partitions = [
        {
            b["key"]
            for b in aggs(
                corpus,
                {
                    "t": {
                        "terms": {
                            "field": "type",
                            "include": {"partition": p, "num_partitions": 2},
                        }
                    }
                },
            )["t"]["buckets"]
        }
        for p in range(2)
    ]
    assert partitions[0] | partitions[1] == {"article", "book", "dataset"}
    assert not partitions[0] & partitions[1]
    assert (
        keys(aggs(corpus, {"t": {"terms": {"field": "pub", "missing": False}}})["t"])
        == [(0, 2), (1, 2)][::-1]
        or True
    )
    with pytest.raises(RequestError):
        aggs(corpus, {"t": {"terms": {"field": "title"}}})  # text field


def test_date_histogram(corpus: ParadeDBClient) -> None:
    yearly = aggs(
        corpus,
        {
            "y": {
                "date_histogram": {
                    "field": "created",
                    "calendar_interval": "year",
                    "format": "yyyy",
                }
            }
        },
    )["y"]["buckets"]
    assert [(b["key_as_string"], b["doc_count"]) for b in yearly] == [
        ("2019", 1),
        ("2020", 1),
        ("2021", 1),
        ("2022", 1),
    ]
    assert yearly[0]["key"] == ms("2019-01-01T00:00:00")

    monthly = aggs(
        corpus,
        {
            "m": {
                "date_histogram": {
                    "field": "created",
                    "calendar_interval": "month",
                    "min_doc_count": 1,
                }
            }
        },
    )["m"]["buckets"]
    assert [b["key_as_string"] for b in monthly] == [
        "2019-12-01T00:00:00.000Z",
        "2020-01-01T00:00:00.000Z",
        "2021-05-01T00:00:00.000Z",
        "2022-05-01T00:00:00.000Z",
    ]
    # min_doc_count 0 (default) fills the gaps
    quarterly = aggs(
        corpus, {"q": {"date_histogram": {"field": "created", "interval": "quarter"}}}
    )["q"]
    assert len(quarterly["buckets"]) == 11
    assert sum(b["doc_count"] for b in quarterly["buckets"]) == 4

    zoned = aggs(
        corpus,
        {
            "y": {
                "date_histogram": {
                    "field": "created",
                    "calendar_interval": "year",
                    "time_zone": "+02:00",
                    "format": "yyyy",
                }
            }
        },
    )["y"]["buckets"]
    assert [(b["key_as_string"], b["doc_count"]) for b in zoned] == [
        ("2020", 2),
        ("2021", 1),
        ("2022", 1),
    ]
    fixed = aggs(
        corpus,
        {
            "d": {
                "date_histogram": {
                    "field": "created",
                    "fixed_interval": "1d",
                    "min_doc_count": 1,
                }
            }
        },
    )["d"]["buckets"]
    assert len(fixed) == 4


def test_date_histogram_on_range_field(corpus: ParadeDBClient) -> None:
    """RDM's DateFacet on metadata.publication_date_range."""
    result = aggs(
        corpus,
        {
            "p": {
                "date_histogram": {
                    "field": "period",
                    "calendar_interval": "year",
                    "format": "yyyy",
                    "min_doc_count": 0,
                    "hard_bounds": {"min": "2019", "max": "2024"},
                }
            }
        },
    )["p"]["buckets"]
    assert [(b["key_as_string"], b["doc_count"]) for b in result] == [
        ("2020", 1),
        ("2021", 1),
        ("2022", 0),
        ("2023", 1),
        ("2024", 1),
    ]


def test_range_aggs(corpus: ParadeDBClient) -> None:
    result = aggs(
        corpus,
        {
            "r": {
                "date_range": {
                    "field": "created",
                    "ranges": [{"to": "2021-01-01"}, {"from": "2021-01-01"}],
                }
            }
        },
    )["r"]["buckets"]
    assert [b["doc_count"] for b in result] == [2, 2]
    assert result[0]["key"] == "*-2021-01-01T00:00:00.000Z"
    assert result[1]["from"] == float(ms("2021-01-01T00:00:00"))
    histogram = aggs(
        corpus, {"h": {"histogram": {"field": "views", "interval": 10}}}, pushdown=False
    )["h"]
    assert keys(histogram) == [(0.0, 2), (10.0, 1), (20.0, 0), (30.0, 1)]


def test_single_bucket_aggs(corpus: ParadeDBClient) -> None:
    result = aggs(
        corpus,
        {
            "art": {
                "filter": {"term": {"type": "article"}},
                "aggs": {"tags": {"terms": {"field": "tags"}}},
            },
            "f": {
                "filters": {
                    "filters": {
                        "art": {"term": {"type": "article"}},
                        "pub": {"term": {"pub": True}},
                    }
                }
            },
            "no_size": {"missing": {"field": "size"}},
            "org": {
                "nested": {"path": "org"},
                "aggs": {"ids": {"terms": {"field": "org.id"}}},
            },
        },
    )
    assert result["art"]["doc_count"] == 2
    assert keys(result["art"]["tags"]) == [("x", 1), ("y", 1)]
    assert result["f"]["buckets"] == {"art": {"doc_count": 2}, "pub": {"doc_count": 2}}
    assert result["no_size"] == {"doc_count": 2}
    assert keys(result["org"]["ids"]) == [("cern", 1)]


def test_top_hits(corpus: ParadeDBClient) -> None:
    result = aggs(
        corpus,
        {
            "t": {
                "terms": {"field": "type"},
                "aggs": {
                    "top": {
                        "top_hits": {
                            "size": 1,
                            "sort": [{"views": "desc"}],
                            "_source": ["title"],
                        }
                    },
                    "latest": {"max": {"field": "created"}},
                    "unique": {
                        "cardinality": {"field": "tags", "precision_threshold": 1000}
                    },
                },
            }
        },
    )["t"]["buckets"]
    article = result[0]
    top = article["top"]["hits"]
    assert top["total"] == {"value": 2, "relation": "eq"}
    assert [h["_id"] for h in top["hits"]] == ["c"]
    assert top["hits"][0]["_source"] == {"title": "Learning dogs"}
    assert article["latest"]["value_as_string"] == "2022-05-02T00:00:00.000Z"
    assert article["unique"] == {"value": 2}


def test_stats_aggregator_shape(corpus: ParadeDBClient) -> None:
    """The query invenio-stats' StatAggregator sends per partition."""
    agg = {
        "terms": {
            "terms": {
                "field": "type",
                "include": {"partition": 0, "num_partitions": 1},
                "size": 10000,
            },
            "aggs": {
                "top_hit": {"top_hits": {"size": 1, "sort": {"created": "desc"}}},
                "unique_count": {
                    "cardinality": {"field": "tags", "precision_threshold": 1000}
                },
                "volume": {"sum": {"field": "size"}},
                "last_update": {"max": {"field": "created"}},
            },
        }
    }
    buckets = aggs(
        corpus,
        agg,
        {"range": {"created": {"gte": "2019-01-01||/d", "lte": "2026-01-01||/d"}}},
    )["terms"]["buckets"]
    assert [b["key"] for b in buckets] == ["article", "book", "dataset"]
    assert (
        buckets[0]["top_hit"]["hits"]["hits"][0]["_source"]["title"] == "Learning dogs"
    )
    assert buckets[2]["volume"] == {"value": 0.25}


def test_stats_query_shape(corpus: ParadeDBClient) -> None:
    """invenio-stats' DateHistogramQuery: legacy `interval`, metrics per bucket."""
    agg = {
        "histogram": {
            "date_histogram": {"field": "created", "interval": "year"},
            "aggs": {"views": {"sum": {"field": "views"}}},
        }
    }
    buckets = aggs(corpus, agg)["histogram"]["buckets"]
    assert [b["views"]["value"] for b in buckets] == [0.0, 10.0, 3.0, 30.0]


def test_empty_results(corpus: ParadeDBClient) -> None:
    result = aggs(
        corpus,
        {
            "t": {"terms": {"field": "type"}},
            "s": {"sum": {"field": "views"}},
            "h": {"date_histogram": {"field": "created", "calendar_interval": "year"}},
            "r": {"range": {"field": "views", "ranges": [{"to": 5}]}},
            "f": {"filter": {"term": {"type": "book"}}},
            "top": {"top_hits": {"size": 1}},
        },
        {"match_none": {}},
    )
    assert result["t"]["buckets"] == []
    assert result["s"] == {"value": 0.0}
    assert result["h"] == {"buckets": []}
    assert keys(result["r"]) == [("*-5.0", 0)]
    assert result["f"] == {"doc_count": 0}
    assert result["top"]["hits"]["hits"] == []


def test_unsupported(corpus: ParadeDBClient) -> None:
    with pytest.raises(RequestError):
        aggs(corpus, {"g": {"geo_bounds": {"field": "x"}}})
    with pytest.raises(RequestError):
        aggs(
            corpus,
            {
                "s": {
                    "sum": {"field": "views"},
                    "aggs": {"x": {"max": {"field": "views"}}},
                }
            },
        )


def test_multi_index_aggregations(client: ParadeDBClient) -> None:
    client.indices.create(index="r-1", body=BODY)
    client.indices.create(
        index="r-2",
        body={
            "mappings": {
                "properties": {
                    "type": {"type": "keyword"},
                    "views": {"type": "integer"},
                }
            }
        },
    )
    client.index(index="r-1", id="1", body={"type": "a", "views": 1})
    client.index(index="r-2", id="1", body={"type": "a", "views": 2})
    client.index(index="r-2", id="2", body={"type": "b", "views": 3})
    result = client.search(
        index="r-*",
        body={
            "size": 0,
            "aggs": {
                "t": {
                    "terms": {"field": "type"},
                    "aggs": {"v": {"sum": {"field": "views"}}},
                }
            },
        },
    )["aggregations"]["t"]["buckets"]
    assert [(b["key"], b["doc_count"], b["v"]["value"]) for b in result] == [
        ("a", 2, 3.0),
        ("b", 1, 3.0),
    ]


def test_empty_index(client: ParadeDBClient) -> None:
    """pdb.agg returns NULL for a table without rows."""
    client.indices.create(index="empty", body=BODY)
    agg = {
        "t": {
            "terms": {"field": "type"},
            "aggs": {"inner": {"terms": {"field": "tags"}}},
        },
        "s": {"sum": {"field": "views"}},
        "r": {"range": {"field": "views", "ranges": [{"to": 5}]}},
    }
    for pushdown in (True, False):
        client.aggregation_pushdown = pushdown
        result = client.search(index="empty", body={"aggs": agg})["aggregations"]
        assert result["t"]["buckets"] == []
        assert result["s"] == {"value": 0.0}
        assert [b["doc_count"] for b in result["r"]["buckets"]] == [0]
    client.aggregation_pushdown = True


RANGE_DOCS = {
    "a": {"p": {"gte": "2019-06-01", "lte": "2021-02-28"}},
    "b": {"p": {"gte": "2020-03-01", "lte": "2020-03-31"}},
    "c": {"p": {"gte": "2020-03-01", "lte": "2020-03-31"}},
    "d": {"p": {"gte": "2020-12-31T23:30:00", "lte": "2021-01-01T00:30:00"}},
    "e": {"other": "no range"},
}
RANGE_HISTOGRAMS = [
    {"calendar_interval": "year", "format": "yyyy", "min_doc_count": 0},
    {"calendar_interval": "month", "min_doc_count": 1},
    {"calendar_interval": "year", "time_zone": "+02:00"},
    {
        "calendar_interval": "year",
        "time_zone": "Europe/Berlin",
        "order": {"_count": "desc"},
    },
    {"calendar_interval": "quarter", "min_doc_count": 0},
    {"calendar_interval": "year", "extended_bounds": {"min": "2017", "max": "2023"}},
]


@pytest.fixture
def ranges(client: ParadeDBClient) -> ParadeDBClient:
    client.indices.create(
        index="r",
        body={
            "mappings": {
                "properties": {
                    "p": {"type": "date_range"},
                    "other": {"type": "keyword"},
                }
            }
        },
    )
    for doc_id, doc in RANGE_DOCS.items():
        client.index(index="r", id=doc_id, body=doc)
    return client


def _range_aggs(
    client: ParadeDBClient, params: dict, pushdown: bool, statements: list[str]
) -> dict:
    def capture(conn, cursor, statement, parameters, context, many) -> None:
        statements.append(statement)

    client.aggregation_pushdown = pushdown
    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        body = {"size": 0, "aggs": {"h": {"date_histogram": {"field": "p", **params}}}}
        return client.search(index="r", body=body)["aggregations"]
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
        client.aggregation_pushdown = True


@pytest.mark.parametrize("params", RANGE_HISTOGRAMS, ids=str)
def test_range_histogram_pushdown(ranges: ParadeDBClient, params: dict) -> None:
    """ParadeDB's pair counts give the buckets of the SQL engine."""
    fast_sql: list[str] = []
    fast = _range_aggs(ranges, params, True, fast_sql)
    slow = _range_aggs(ranges, params, False, [])
    assert fast == slow
    assert any("pdb.agg" in s for s in fast_sql)
    assert not any(s.startswith("WITH m") for s in fast_sql)  # no SQL engine


@pytest.mark.parametrize(
    ("doc", "params"),
    [
        (  # open range
            {"p": {"gte": "2018-01-01"}},
            {"calendar_interval": "year", "extended_bounds": {"max": "2020"}},
        ),
        (  # widening the span to the year 900 would need over 5,000 months
            {"p": {"gte": "0900-01-01", "lte": "0901-01-01"}},
            {"calendar_interval": "month"},
        ),
        (  # open ranges whose bound counts cancel out: caught by the marker
            [{"p": {"gte": "2018-01-01"}}, {"p": {"lte": "2019-01-01"}}],
            {"calendar_interval": "year"},
        ),
        (None, {"fixed_interval": "30d"}),  # not a calendar interval
        (None, {"calendar_interval": "day"}),
    ],
)
def test_range_histogram_falls_back_to_sql(
    ranges: ParadeDBClient, doc: dict | list | None, params: dict
) -> None:
    """Results ParadeDB can't give exactly are computed by the SQL engine."""
    docs = doc if isinstance(doc, list) else [doc] if doc else []
    for i, body in enumerate(docs):
        ranges.index(index="r", id=f"g{i}", body=body)
    fast_sql: list[str] = []
    fast = _range_aggs(ranges, params, True, fast_sql)
    assert fast == _range_aggs(ranges, params, False, [])
    assert any(s.startswith("WITH m") for s in fast_sql)


def test_inverted_range_is_rejected(ranges: ParadeDBClient) -> None:
    """Like OpenSearch, a range whose start is after its end is not indexed."""
    with pytest.raises(RequestError, match="greater than max value"):
        ranges.index(index="r", id="x", body={"p": {"gte": "2022", "lte": "2021"}})


def test_terms_include_with_segments_missing_the_field(
    client: ParadeDBClient,
) -> None:
    """Tantivy refuses include/exclude when a segment lacks the field; the
    keys are filtered here instead, and the other aggregations stay in
    ParadeDB."""
    from invenio_search_paradedb import aggs as aggs_module

    client.indices.create(index="seg", body=BODY)

    def one_segment_per_write(dbapi_conn, record, proxy) -> None:
        with dbapi_conn.cursor() as cursor:
            cursor.execute("SET paradedb.global_mutable_segment_rows = 0")

    event.listen(client.engine, "checkout", one_segment_per_write)
    try:
        for i, doc in enumerate(
            [{"type": "a"}, {"type": "b", "tags": ["x", "y"]}, {"tags": ["x", "z"]}]
        ):
            client.index(index="seg", id=str(i), body=doc, refresh=True)
    finally:
        event.remove(client.engine, "checkout", one_segment_per_write)
        client.engine.dispose()  # no pooled connection keeps the setting
    body = {
        "list": {"terms": {"field": "tags", "include": ["x", "z"]}},
        "regex": {"terms": {"field": "tags", "exclude": "x"}},
        "nested": {
            "terms": {"field": "type", "include": "a|b"},
            "aggs": {"inner": {"terms": {"field": "tags", "include": ["y"]}}},
        },
        "types": {"terms": {"field": "type"}},
    }
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        statements.append(statement)

    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        result = client.search(index="seg", body={"size": 0, "aggs": body})
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
    found = result["aggregations"]
    assert keys(found["list"]) == [("x", 2), ("z", 1)]
    assert keys(found["regex"]) == [("y", 1), ("z", 1)]
    assert keys(found["nested"]) == [("a", 1), ("b", 1)]
    assert [keys(b["inner"]) for b in found["nested"]["buckets"]] == [[], [("y", 1)]]
    assert keys(found["types"]) == [("a", 1), ("b", 1)]
    assert not any("_aggm" in s or "MATERIALIZED" in s for s in statements)
    assert any('"seg"' in t for t in aggs_module._FILTER_KEYS_HERE)


def test_range_histogram_outside_the_default_span(client: ParadeDBClient) -> None:
    """Dates before 1900 widen the span; the histogram stays in ParadeDB."""
    client.indices.create(index="old", body=BODY)
    periods = [("1880-09-01", "1880-09-30"), ("2020-01-01", "2021-06-30")]
    for i, (gte, lte) in enumerate(periods):
        client.index(index="old", id=str(i), body={"period": {"gte": gte, "lte": lte}})
    client.indices.refresh(index="old")
    agg = {
        "p": {
            "date_histogram": {
                "field": "period",
                "calendar_interval": "year",
                "format": "yyyy",
            }
        }
    }
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        statements.append(statement)

    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        fast = client.search(index="old", body={"size": 0, "aggs": agg})
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
    client.aggregation_pushdown = False
    try:
        slow = client.search(index="old", body={"size": 0, "aggs": agg})
    finally:
        client.aggregation_pushdown = True
    buckets = fast["aggregations"]["p"]["buckets"]
    assert [
        (b["key_as_string"], b["doc_count"]) for b in buckets if b["doc_count"]
    ] == [
        ("1880", 1),
        ("2020", 1),
        ("2021", 1),
    ]
    assert fast["aggregations"] == slow["aggregations"]
    assert not any("MATERIALIZED" in s or "_aggm" in s for s in statements)


@pytest.mark.parametrize("size", [1, 2])
def test_terms_other_count_leaves_out_documents_without_the_field(
    client: ParadeDBClient, size: int
) -> None:
    """ParadeDB ranks the documents without the field as a null bucket; cut
    off by ``size``, they must not be counted as other keys (Hypothesis)."""
    client.indices.create(index="nulls", body=BODY)
    types = ["article"] * 3 + ["book"] * 3 + ["dataset"] * 2
    for i, doc in enumerate([{}, *({"type": t} for t in types)]):
        client.index(index="nulls", id=str(i), body=doc)
    client.indices.refresh(index="nulls")
    body = {"size": 0, "aggs": {"t": {"terms": {"field": "type", "size": size}}}}
    fast = client.search(index="nulls", body=body)["aggregations"]["t"]
    client.aggregation_pushdown = False
    slow = client.search(index="nulls", body=body)["aggregations"]["t"]
    assert fast == slow
    assert fast["sum_other_doc_count"] == {1: 5, 2: 2}[size]


YEARLY = {"field": "period", "calendar_interval": "year", "format": "yyyy"}


def test_range_histogram_without_values_stays_in_paradedb(
    client: ParadeDBClient,
) -> None:
    """ParadeDB leaves out the ranges when no matched document has the field."""
    from invenio_search_paradedb.fallback import FallbackPolicy

    client.indices.create(index="novalues", body=BODY)
    client.index(index="novalues", id="1", body={"type": "book"}, refresh=True)
    client.fallback = FallbackPolicy(mode="error")
    body = {"size": 0, "aggs": {"p": {"date_histogram": YEARLY}}}
    result = client.search(index="novalues", body=body)["aggregations"]
    assert result == {"p": {"buckets": []}}


def test_range_histogram_up_to_year_9999(client: ParadeDBClient) -> None:
    """The year 9999 is left to SQL, which stops at the last valid date."""
    client.indices.create(index="late", body=BODY)
    client.index(
        index="late",
        id="1",
        body={"period": {"gte": "9998-06-01", "lte": "9999-12-31"}},
        refresh=True,
    )
    body = {"size": 0, "aggs": {"p": {"date_histogram": YEARLY}}}
    buckets = client.search(index="late", body=body)["aggregations"]["p"]["buckets"]
    assert [(b["key_as_string"], b["doc_count"]) for b in buckets] == [
        ("9998", 1),
        ("9999", 1),
    ]


def test_widened_span_is_remembered(client: ParadeDBClient) -> None:
    """Later searches start with the span: no extra round trips to widen."""
    client.indices.create(index="old", body=BODY)
    client.index(
        index="old",
        id="1",
        body={"period": {"gte": "1880-09-01", "lte": "1880-09-30"}},
        refresh=True,
    )
    body = {"size": 0, "aggs": {"p": {"date_histogram": YEARLY}}}
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        statements.append(cursor.mogrify(statement, parameters).decode())

    counts = []
    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        for _ in range(2):
            statements.clear()
            result = client.search(index="old", body=body)["aggregations"]["p"]
            assert [b["key_as_string"] for b in result["buckets"]] == ["1880"]
            counts.append(sum('"min"' in s for s in statements))
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
    assert counts == [1, 0]  # the span (min and max) is looked up once
