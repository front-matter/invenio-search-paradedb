"""Queries run inside ParadeDB: checks on the query plans.

A search is fast when ParadeDB answers it from its index: the query is a
Tantivy query (no ``Filter:`` evaluated on the table rows), sorted searches
use the Top K scan, and aggregations the Aggregate Scan. These tests read the
plans of the statements a search sends, so that a change that moves a query
to SQL shows up as a failure rather than as a slow search.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from opensearchpy import helpers
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from test_search import BODY, DOCS, SORT_FIELDS

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident

pytestmark = pytest.mark.paradedb


@pytest.fixture(scope="module")
def corpus(paradedb_engine: Engine) -> Iterator[ParadeDBClient]:
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    client = ParadeDBClient(paradedb_engine, schema)
    body = {
        **BODY,
        "settings": {**BODY["settings"], "index.paradedb.sort_fields": SORT_FIELDS},
    }
    client.indices.create(index="rec", body=body)
    helpers.bulk(
        client, [{"_index": "rec", "_id": i, "_source": d} for i, d in DOCS.items()]
    )
    yield client
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))


def plans(
    client: ParadeDBClient, body: dict[str, Any], index: str = "rec"
) -> dict[str, str]:
    """``EXPLAIN`` of the hits and the aggregation statements of a search."""
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        statements.append(cursor.mogrify(statement, parameters).decode())

    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        client.search(index=index, body=body)
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
    found = {
        "hits": next((s for s in statements if "_score" in s and "LIMIT" in s), None),
        "aggs": next(
            (s.split("; ", 1)[1] for s in statements if "pdb.agg(" in s), None
        ),
    }
    result = {}
    with client.engine.connect() as conn:
        for name, sql in found.items():
            if sql is not None:
                rows = conn.execute(text("EXPLAIN " + sql))
                result[name] = "\n".join(row[0] for row in rows)
    return result


def heap_filters(plan: str) -> list[str]:
    """SQL evaluated on the rows: ``Filter:`` lines of the plan, and
    ``heap_filter`` clauses ParadeDB folded into its query (inside OR)."""
    return [
        line.strip()
        for line in plan.splitlines()
        if "Filter:" in line or "heap_filter" in line
    ]


PUSHED_DOWN = [
    {"match_all": {}},
    {"term": {"type": "article"}},
    {"term": {"ident": "ABC-1"}},  # normalized keyword
    {"term": {"views": 10}},
    {"term": {"pub": True}},
    {"term": {"created": "2021-05-02"}},
    {"terms": {"type": ["article", "book"]}},
    {"terms": {"views": [3, 30]}},
    {"ids": {"values": ["a", "c"]}},
    {"term": {"_id": "a"}},
    {"match": {"title": "dogs cats"}},
    {"match": {"title": {"query": "dogs cats", "operator": "and"}}},
    {"match": {"title": {"query": "dgs", "fuzziness": 1}}},
    {"match": {"name": {"query": "Mül", "analyzer": "accent"}}},
    {"match_phrase": {"title": {"query": "learning dogs", "slop": 1}}},
    {"match_phrase_prefix": {"title": "learning do"}},
    {"match_bool_prefix": {"title": "learning do"}},
    {"prefix": {"type": "art"}},
    {"fuzzy": {"type": "artcle"}},
    {"range": {"views": {"gte": 3, "lt": 30}}},
    {"range": {"created": {"gte": "2020", "lte": "now"}}},
    {"range": {"period": {"gte": "2020-06-01", "relation": "intersects"}}},
    {"exists": {"field": "pub"}},
    {"exists": {"field": "title"}},  # text: index.paradedb.field_names
    {
        "bool": {
            "must": [{"match": {"title": "dogs"}}],
            "filter": [{"term": {"pub": True}}],
        }
    },
    {"bool": {"must_not": [{"term": {"type": "book"}}]}},
    {"bool": {"should": [{"term": {"type": "book"}}, {"match": {"title": "dogs"}}]}},
    {
        "bool": {
            "must": [{"match": {"title": "dogs"}}],
            "should": [{"term": {"type": "article"}}],
        }
    },
    {
        "bool": {
            "should": [{"term": {"type": t}} for t in ("article", "book", "dataset")],
            "minimum_should_match": 2,
        }
    },
    {"dis_max": {"queries": [{"term": {"type": "book"}}, {"match": {"title": "x"}}]}},
    {"multi_match": {"query": "dogs", "fields": ["title^2", "creators.name"]}},
    {"query_string": {"query": "title:dogs AND type:article"}},
    {"query_string": {"query": "dogs"}},  # index.query.default_field
    {"constant_score": {"filter": {"term": {"type": "article"}}, "boost": 2}},
    {"match": {"title": {"query": "dogs", "boost": 3}}},
]


@pytest.mark.parametrize("query", PUSHED_DOWN, ids=str)
def test_query_runs_in_paradedb(corpus: ParadeDBClient, query: dict) -> None:
    plan = plans(corpus, {"query": query})["hits"]
    assert "Custom Scan (ParadeDB" in plan, plan
    assert heap_filters(plan) == [], plan


SQL_FALLBACK = [
    {"wildcard": {"type": "a*t*e"}},  # no ParadeDB regex on JSON fields
    {"regexp": {"type": "art.*"}},
    {"range": {"size": {"gte": 0.5}}},  # float values match no numrange
    {"range": {"type": {"gte": "b"}}},  # keyword ranges
    {"term": {"type": {"value": "ARTICLE", "case_insensitive": True}}},
]


@pytest.mark.parametrize("query", SQL_FALLBACK, ids=str)
def test_known_sql_fallbacks(corpus: ParadeDBClient, query: dict) -> None:
    """Queries pg_search 0.27.1 can't express on JSON fields filter rows in SQL.

    If one of these fails, ParadeDB has learnt it: move it to PUSHED_DOWN.
    """
    plan = plans(corpus, {"query": query})["hits"]
    assert heap_filters(plan), plan


def test_rdm_search_uses_top_k_and_aggregate_scan(corpus: ParadeDBClient) -> None:
    """The shape of an InvenioRDM records search: query, filters, facets."""
    body = {
        "query": {
            "bool": {
                "must": [{"query_string": {"query": "dogs"}}],
                "filter": [{"term": {"pub": True}}, {"range": {"views": {"gte": 0}}}],
            }
        },
        "sort": [{"created": "desc"}],
        "size": 2,
        "aggs": {
            "type": {"terms": {"field": "type"}},
            "tags": {"terms": {"field": "tags", "include": ["x", "y"]}},
            "period": {
                "date_histogram": {"field": "period", "calendar_interval": "year"}
            },
        },
    }
    result = plans(corpus, body)
    assert "TopKScanExecState" in result["hits"], result["hits"]
    assert heap_filters(result["hits"]) == [], result["hits"]
    assert "ParadeDB Aggregate Scan" in result["aggs"], result["aggs"]
