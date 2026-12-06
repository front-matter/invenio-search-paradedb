"""Execution paths: which search parts run in ParadeDB, which in SQL.

Layer 1 of TESTING.md. A search part that falls back to SQL still returns
correct results, only slower, so result tests don't notice when a change (or
unexpected data) moves it out of ParadeDB. These tests run every supported
query and aggregation with ``SEARCH_PARADEDB_FALLBACK = "error"``, which
rejects a search as soon as any part needs SQL, on a corpus of awkward
documents: each written to its own index segment, with missing fields, empty
arrays, dates before 1000 and after 2100. They also check:

* that the planned SQL fallbacks still fall back (if one passes, ParadeDB
  learnt it: move it to the ParadeDB list) and give the SQL engine's results;
* that pushed-down aggregations give the same results as the SQL engine;
* the number of statements (database round trips) a search sends;
* the Top K scan for sorted searches.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from opensearchpy.exceptions import RequestError
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from test_pushdown import PUSHED_DOWN, SQL_FALLBACK, plans
from test_search import BODY, DOCS, SORT_FIELDS

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident
from invenio_search_paradedb.fallback import FallbackPolicy

pytestmark = pytest.mark.paradedb

INDEX = "paths"

# Regular documents (closed ranges only: an open range leaves the
# publication date histogram to SQL, see test_open_ranges_fall_back).
AWKWARD: dict[str, dict[str, Any]] = {
    **{k: v for k, v in DOCS.items() if k != "c"},
    "c": {**DOCS["c"], "period": {"gte": "2023-01-01", "lte": "2023-06-30"}},
    "few-fields": {"type": "article"},
    "empty-arrays": {"tags": [], "views": 7, "creators": []},
    "1880s": {
        "title": "Old",
        "created": "1880-09-01",
        "period": {"gte": "1880-09-01", "lte": "1880-09-30"},
    },
    "year-900": {
        "created": "0900-01-01",
        "period": {"gte": "0900-01-01", "lte": "0901-01-01"},
    },
    "future": {
        "type": "dataset",
        "tags": ["z"],
        "period": {"gte": "2150-01-01", "lte": "2150-02-01"},
    },
}


@contextmanager
def one_segment_per_write(engine: Engine) -> Iterator[None]:
    """Every write creates its own index segment (no mutable segment)."""

    def setting(dbapi_conn: Any, record: Any, proxy: Any) -> None:
        with dbapi_conn.cursor() as cursor:
            cursor.execute("SET paradedb.global_mutable_segment_rows = 0")

    event.listen(engine, "checkout", setting)
    try:
        yield
    finally:
        event.remove(engine, "checkout", setting)
        engine.dispose()  # no pooled connection keeps the setting


@pytest.fixture(scope="module")
def corpus(paradedb_engine: Engine) -> Iterator[ParadeDBClient]:
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    client = ParadeDBClient(paradedb_engine, schema)
    body = {
        **BODY,
        "settings": {**BODY["settings"], "index.paradedb.sort_fields": SORT_FIELDS},
    }
    client.indices.create(index=INDEX, body=body)
    with one_segment_per_write(paradedb_engine):
        for doc_id, doc in AWKWARD.items():
            client.index(index=INDEX, id=doc_id, body=doc)
    client.indices.refresh(index=INDEX)
    yield client
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))


@pytest.fixture()
def strict(corpus: ParadeDBClient) -> Iterator[ParadeDBClient]:
    """The corpus client rejecting every search part that needs SQL."""
    saved = corpus.fallback
    corpus.fallback = FallbackPolicy(mode="error")
    yield corpus
    corpus.fallback = saved


def search(client: ParadeDBClient, body: dict[str, Any], **kw: Any) -> dict:
    return client.search(index=INDEX, body={"size": 0, **body}, **kw)


def sql_engine(client: ParadeDBClient, body: dict[str, Any]) -> dict:
    """The aggregations computed by the SQL engine (the reference)."""
    saved = client.fallback, client.aggregation_pushdown
    client.fallback, client.aggregation_pushdown = FallbackPolicy(), False
    try:
        return search(client, body)["aggregations"]
    finally:
        client.fallback, client.aggregation_pushdown = saved


def test_corpus_has_one_segment_per_document(corpus: ParadeDBClient) -> None:
    with corpus.engine.connect() as conn:
        index = conn.execute(
            text(
                "SELECT i.indexrelid::regclass::text FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_am a ON a.oid = c.relam AND a.amname = 'bm25' "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema"
            ),
            {"schema": corpus.schema},
        ).scalar_one()
        segments = conn.execute(
            text("SELECT count(*) FROM pdb.index_segments(CAST(:i AS regclass))"),
            {"i": index},
        ).scalar_one()
    assert segments >= 3  # ParadeDB merges some in the background


# -- queries -----------------------------------------------------------------


@pytest.mark.parametrize("query", PUSHED_DOWN, ids=str)
def test_query_runs_in_paradedb(strict: ParadeDBClient, query: dict) -> None:
    search(strict, {"query": query, "size": 3})


@pytest.mark.parametrize("query", SQL_FALLBACK, ids=str)
def test_query_falls_back_to_sql(strict: ParadeDBClient, query: dict) -> None:
    with pytest.raises(RequestError, match="query runs in SQL"):
        search(strict, {"query": query})


# -- aggregations --------------------------------------------------------------

YEARLY = {"field": "period", "calendar_interval": "year", "format": "yyyy"}

AGGS_IN_PARADEDB = [
    {"terms": {"field": "type"}},
    {"terms": {"field": "tags", "size": 2}},
    {"terms": {"field": "views"}},
    {"terms": {"field": "pub"}},
    {"terms": {"field": "type", "order": {"_key": "asc"}}},
    {"terms": {"field": "tags", "missing": "none"}},
    {"terms": {"field": "tags", "include": ["x", "z"]}},
    {"terms": {"field": "tags", "include": "[xy]"}},
    {"terms": {"field": "tags", "exclude": ["y"]}},
    {"terms": {"field": "type"}, "aggs": {"t": {"terms": {"field": "tags"}}}},
    {
        "terms": {"field": "type", "include": ["article", "dataset"]},
        "aggs": {"t": {"terms": {"field": "tags", "include": ["y", "z"]}}},
    },
    {"terms": {"field": "type"}, "aggs": {"v": {"stats": {"field": "views"}}}},
    {"range": {"field": "views", "ranges": [{"to": 5}, {"from": 5}]}},
    {"histogram": {"field": "views", "interval": 10}},
    {"min": {"field": "views"}},
    {"max": {"field": "created"}},
    {"min": {"field": "created"}},
    {"sum": {"field": "views"}},
    {"avg": {"field": "views"}},
    {"stats": {"field": "views"}},
    {"value_count": {"field": "views"}},
    {"cardinality": {"field": "type"}},
    {"date_histogram": YEARLY},  # 900 to 2150: the span widens
    {"date_histogram": {**YEARLY, "min_doc_count": 0}},
]

AGGS_IN_SQL = [
    {"filter": {"term": {"type": "article"}}},
    {"filters": {"filters": {"a": {"term": {"type": "article"}}}}},
    {"missing": {"field": "tags"}},
    {"date_histogram": {"field": "created", "calendar_interval": "year"}},
    {"date_range": {"field": "created", "ranges": [{"to": "2000"}]}},
    {"terms": {"field": "type", "min_doc_count": 0}},
    {"top_hits": {"size": 1, "sort": [{"views": "desc"}]}},
    {"percentiles": {"field": "views", "percents": [50]}},
    {"nested": {"path": "org"}, "aggs": {"o": {"terms": {"field": "org.id"}}}},
    # 900 to 2150 in months: more than 5,000 buckets
    {"date_histogram": {**YEARLY, "calendar_interval": "month"}},
]


def _ids(aggs: list[dict]) -> list[str]:
    return [str(a)[:80] for a in aggs]


@pytest.mark.parametrize("agg", AGGS_IN_PARADEDB, ids=_ids(AGGS_IN_PARADEDB))
def test_aggregation_runs_in_paradedb(strict: ParadeDBClient, agg: dict) -> None:
    body = {"aggs": {"a": agg}}
    assert search(strict, body)["aggregations"] == sql_engine(strict, body)


@pytest.mark.parametrize("agg", AGGS_IN_SQL, ids=_ids(AGGS_IN_SQL))
def test_aggregation_falls_back_to_sql(strict: ParadeDBClient, agg: dict) -> None:
    body = {"aggs": {"a": agg}}
    with pytest.raises(RequestError, match="run in SQL"):
        search(strict, body)
    strict.fallback = FallbackPolicy()
    assert search(strict, body)["aggregations"] == sql_engine(strict, body)


def test_query_in_sql_sends_aggregations_to_sql(corpus: ParadeDBClient) -> None:
    body = {
        "query": SQL_FALLBACK[0],
        "aggs": {"t": {"terms": {"field": "type"}}},
    }
    assert search(corpus, body)["aggregations"] == sql_engine(corpus, body)


def test_open_ranges_fall_back(client: ParadeDBClient) -> None:
    """An open range can't be counted from range starts and ends."""
    client.indices.create(index="open", body=BODY)
    client.index(index="open", id="1", body={"period": {"gte": "2023-01-01"}})
    client.indices.refresh(index="open")
    body = {"size": 0, "aggs": {"p": {"date_histogram": YEARLY}}}
    client.fallback = FallbackPolicy(mode="error")
    with pytest.raises(RequestError, match="ParadeDB's result is incomplete"):
        client.search(index="open", body=body)


# -- round trips and plans ---------------------------------------------------


def statements(client: ParadeDBClient, body: dict[str, Any]) -> list[str]:
    seen: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        seen.append(statement)

    search(client, body)  # warm the catalog cache of the connection
    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        search(client, body)
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
    return seen


@pytest.mark.parametrize(
    ("body", "budget"),
    [
        ({"query": {"term": {"type": "article"}}, "size": 10}, 3),
        ({"query": {"match_all": {}}, "sort": [{"created": "desc"}], "size": 5}, 3),
        ({"size": 10, "track_total_hits": False}, 2),
        ({"aggs": {"t": {"terms": {"field": "type"}}}}, 3),
        (
            {
                "size": 10,
                "aggs": {
                    "t": {"terms": {"field": "tags", "include": ["x", "z"]}},
                    "v": {"stats": {"field": "views"}},
                    "p": {"date_histogram": YEARLY},
                },
            },
            # catalog, hits, count, aggregations: the histogram's wider span
            # and the include workaround are remembered from the first search
            4,
        ),
    ],
    ids=["query", "sorted", "no-total", "facet", "rdm-like"],
)
def test_statement_budget(
    strict: ParadeDBClient, body: dict[str, Any], budget: int
) -> None:
    """Each statement is a round trip (about 7 ms to a hosted database)."""
    assert len(statements(strict, body)) <= budget


@pytest.mark.parametrize("field", ["created", "views", "type", "size"])
def test_sorted_search_uses_top_k(corpus: ParadeDBClient, field: str) -> None:
    for order in ("asc", "desc"):
        plan = plans(corpus, {"sort": [{field: order}], "size": 3}, INDEX)["hits"]
        assert "TopKScanExecState" in plan, plan
