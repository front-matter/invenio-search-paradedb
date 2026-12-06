"""Search parts that run in SQL: reporting, error mode and limits."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from opensearchpy import helpers
from opensearchpy.exceptions import RequestError
from sqlalchemy import text
from sqlalchemy.engine import Engine
from test_search import BODY, DOCS

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident
from invenio_search_paradedb.fallback import FallbackPolicy, _milliseconds

WILDCARD = {"wildcard": {"type": "a*t*e"}}  # runs in SQL (no regex on JSON)
REFUSED = {"r": {"range": {"field": "views", "ranges": []}}}  # pdb.agg refuses
SQL_ONLY = {"f": {"filters": {"filters": {"a": {"term": {"type": "article"}}}}}}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 0),
        ("", 0),
        (0, 0),
        (250, 250),
        ("250", 250),
        ("500ms", 500),
        ("10s", 10_000),
        ("2min", 120_000),
        ("1h", 3_600_000),
    ],
)
def test_timeout_durations(value: Any, expected: int) -> None:
    assert _milliseconds(value) == expected


@pytest.mark.parametrize("value", ["10 seconds", "-1s", "1.5s"])
def test_invalid_timeout(value: str) -> None:
    with pytest.raises(ValueError, match="SEARCH_PARADEDB_FALLBACK_TIMEOUT"):
        FallbackPolicy(timeout=value)


def test_invalid_mode() -> None:
    with pytest.raises(ValueError, match="allow, warn, error"):
        FallbackPolicy(mode="strict")


def test_policy_from_config() -> None:
    policy = FallbackPolicy.from_config(
        {
            "SEARCH_PARADEDB_FALLBACK": "error",
            "SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES": False,
            "SEARCH_PARADEDB_FALLBACK_MAX_ROWS": None,
            "SEARCH_PARADEDB_FALLBACK_TIMEOUT": "1s",
        }
    )
    assert (policy.mode, policy.allow_expensive_queries) == ("error", False)
    assert (policy.max_rows, policy.timeout_ms) == (None, 1000)
    assert FallbackPolicy.from_config({}) == FallbackPolicy()


@pytest.fixture(scope="module")
def corpus(paradedb_engine: Engine) -> Iterator[ParadeDBClient]:
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    client = ParadeDBClient(paradedb_engine, schema)
    client.indices.create(index="rec", body=BODY)
    helpers.bulk(
        client, [{"_index": "rec", "_id": i, "_source": d} for i, d in DOCS.items()]
    )
    yield client
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))


@pytest.fixture()
def policy(corpus: ParadeDBClient) -> Iterator[FallbackPolicy]:
    """A fresh policy on the shared corpus client, restored afterwards."""
    saved = corpus.fallback
    corpus.fallback = FallbackPolicy()
    yield corpus.fallback
    corpus.fallback = saved


def search(client: ParadeDBClient, **body: Any) -> dict[str, Any]:
    return client.search(index="rec", body={"size": 0, **body})


@pytest.mark.paradedb
def test_query_fallback_is_allowed_by_default(
    corpus: ParadeDBClient, policy: FallbackPolicy
) -> None:
    assert search(corpus, query=WILDCARD)["hits"]["total"]["value"] == 2


@pytest.mark.paradedb
def test_query_fallback_in_error_mode(
    corpus: ParadeDBClient, policy: FallbackPolicy
) -> None:
    policy.mode = "error"
    with pytest.raises(RequestError) as exc:
        search(corpus, query={"bool": {"filter": [WILDCARD]}})
    assert exc.value.status_code == 400
    assert "query runs in SQL, not in ParadeDB: wildcard [type]" in str(exc.value)
    # a search ParadeDB runs itself is fine
    search(corpus, query={"term": {"type": "article"}})


@pytest.mark.paradedb
def test_expensive_queries_disallowed(
    corpus: ParadeDBClient, policy: FallbackPolicy
) -> None:
    policy.allow_expensive_queries = False
    with pytest.raises(RequestError) as exc:
        search(corpus, query=WILDCARD)
    assert "[wildcard] queries cannot be executed when " in str(exc.value)
    assert "'SEARCH_PARADEDB_ALLOW_EXPENSIVE_QUERIES' is set to false" in str(exc.value)


@pytest.mark.paradedb
def test_refused_aggregations_are_reported_once(
    corpus: ParadeDBClient, policy: FallbackPolicy
) -> None:
    for _ in range(2):
        result = search(corpus, aggs={**REFUSED, "t": {"terms": {"field": "type"}}})
        assert result["aggregations"]["r"] == {"buckets": []}
    assert [key[1].split(":")[0] for key in policy._warned] == ["ParadeDB refused them"]


@pytest.mark.paradedb
def test_expected_sql_aggregations_are_not_warned(
    corpus: ParadeDBClient, policy: FallbackPolicy
) -> None:
    result = search(corpus, aggs=SQL_ONLY)
    assert result["aggregations"]["f"]["buckets"]["a"]["doc_count"] == 2
    assert policy._warned == set()


@pytest.mark.paradedb
@pytest.mark.parametrize("aggs", [REFUSED, SQL_ONLY])
def test_aggregation_fallback_in_error_mode(
    corpus: ParadeDBClient, policy: FallbackPolicy, aggs: dict
) -> None:
    policy.mode = "error"
    with pytest.raises(RequestError) as exc:
        search(corpus, aggs=aggs)
    assert exc.value.status_code == 400
    assert "run in SQL, not in ParadeDB" in str(exc.value)


@pytest.mark.paradedb
def test_aggregations_over_max_rows_are_empty(
    corpus: ParadeDBClient, policy: FallbackPolicy
) -> None:
    policy.max_rows = 3  # the corpus has 4 documents
    result = search(corpus, aggs={**SQL_ONLY, "t": {"terms": {"field": "type"}}})
    assert result["aggregations"]["f"] == {"buckets": {"a": {"doc_count": 0}}}
    assert result["aggregations"]["t"]["buckets"]  # pushed down: not limited
    assert len(policy._warned) == 1
    policy.max_rows = 4
    result = search(corpus, aggs=SQL_ONLY)
    assert result["aggregations"]["f"]["buckets"]["a"]["doc_count"] == 2


@pytest.mark.paradedb
def test_aggregations_past_the_timeout_are_empty(
    paradedb_engine: Engine, client: ParadeDBClient
) -> None:
    client.indices.create(index="big", body=BODY)
    helpers.bulk(
        client,
        (
            {"_index": "big", "_id": str(i), "_source": {"type": f"t{i % 50}"}}
            for i in range(3000)
        ),
        chunk_size=1000,
    )
    client.fallback = FallbackPolicy(timeout=1)  # 1 ms
    aggs = {"f": {"filters": {"filters": {"a": {"term": {"type": "t1"}}}}}}
    result = client.search(index="big", body={"size": 1, "aggs": aggs})
    assert result["aggregations"]["f"] == {"buckets": {"a": {"doc_count": 0}}}
    assert len(result["hits"]["hits"]) == 1  # the search itself is answered
    client.fallback = FallbackPolicy()
    result = client.search(index="big", body={"size": 0, "aggs": aggs})
    assert result["aggregations"]["f"]["buckets"]["a"]["doc_count"] == 60


@pytest.mark.paradedb
def test_cancelled_search_is_a_query_error(
    paradedb_engine: Engine, corpus: ParadeDBClient
) -> None:
    """A search the database cancels (statement_timeout) is a 400, as a query
    OpenSearch rejects, not an internal error."""
    from sqlalchemy import event

    def short_timeout(dbapi_conn, record, proxy) -> None:
        with dbapi_conn.cursor() as cursor:
            cursor.execute("SET statement_timeout = 200")

    schema = quote_ident(corpus.schema)
    with paradedb_engine.connect() as locker:
        table = locker.execute(
            text(f"SELECT table_name FROM {schema}._indices WHERE name = 'rec'")
        ).scalar_one()
        # the search waits for this lock until its statement_timeout
        locker.execute(text(f"LOCK TABLE {schema}.{quote_ident(table)}"))
        event.listen(paradedb_engine, "checkout", short_timeout)
        try:
            with pytest.raises(RequestError) as exc:
                corpus.search(index="rec", body={"query": {"match_all": {}}})
        finally:
            event.remove(paradedb_engine, "checkout", short_timeout)
            locker.rollback()
    paradedb_engine.dispose()  # no pooled connection keeps the timeout
    assert exc.value.status_code == 400
    assert exc.value.error == "query_shard_exception"
    assert "statement_timeout" in str(exc.value.info)
