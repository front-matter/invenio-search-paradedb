"""Property-based tests (Hypothesis): generated dates, documents and searches.

Example-based tests check the cases someone thought of; these generate the
others: years before 1000, documents without the fields a facet counts,
documents spread over several index segments. Two kinds of properties:

* agreement: ParadeDB's aggregations equal the SQL engine's, for any
  documents and supported aggregations;
* path: supported searches stay in ParadeDB (``SEARCH_PARADEDB_FALLBACK =
  "error"`` raises otherwise), so they don't silently become slow.

The number of examples comes from the Hypothesis profile (tests/conftest.py,
``HYPOTHESIS_PROFILE=dev|ci|thorough``). Failing examples are kept in
``.hypothesis/`` and tried first in later runs; pin important ones with
``@example``.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.engine import Engine
from test_paths import one_segment_per_write
from test_search import BODY

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident
from invenio_search_paradedb.fallback import FallbackPolicy
from invenio_search_paradedb.mapping import normalize_date

# -- dates (no database) -------------------------------------------------------

INSTANTS = st.datetimes(
    min_value=datetime(1, 1, 1),
    max_value=datetime(9999, 12, 31, 23, 59, 59),
    timezones=st.just(UTC),
)


@settings(max_examples=500)
@given(INSTANTS)
@example(datetime(900, 1, 1, tzinfo=UTC))  # glibc writes the year as "900"
@example(datetime(1880, 9, 1, tzinfo=UTC))
def test_normalized_dates_round_trip(moment: datetime) -> None:
    normalized = normalize_date(moment.isoformat(), None)
    assert normalized[:4] == f"{moment.year:04d}"
    assert datetime.fromisoformat(normalized.replace("Z", "+00:00")) == moment


@settings(max_examples=300)
@given(st.dates(min_value=date(1, 1, 1)), st.sampled_from([4, 7, 10]))
def test_partial_dates_start_their_period(day: date, length: int) -> None:
    """``2020`` is 2020-01-01, ``2020-05`` is 2020-05-01, as in OpenSearch."""
    partial = day.isoformat()[:length]
    start = {4: day.replace(month=1, day=1), 7: day.replace(day=1), 10: day}[length]
    assert normalize_date(partial, None) == f"{start.isoformat()}T00:00:00Z"


# -- documents and searches (database) -----------------------------------------

INDEX = "props"


def iso(day: date) -> str:
    return day.isoformat()


def documents(first_year: int, last_year: int) -> st.SearchStrategy[list[dict]]:
    """Documents with any of the fields, or none, dated in the given years."""
    days = st.dates(min_value=date(first_year, 1, 1), max_value=date(last_year, 12, 31))
    period = (
        st.tuples(days, days)
        .map(sorted)
        .map(lambda p: {"gte": iso(p[0]), "lte": iso(p[1])})
    )
    document = st.fixed_dictionaries(
        {},
        optional={
            "type": st.sampled_from(["article", "book", "dataset"]),
            "tags": st.lists(st.sampled_from(["x", "y", "z"]), max_size=3),
            "views": st.integers(0, 1000),
            "pub": st.booleans(),
            "created": days.map(iso),
            "period": period,
        },
    )
    return st.lists(document, min_size=1, max_size=12)


KEYS = st.lists(
    st.sampled_from(["x", "y", "z", "article", "book", "w"]), min_size=1, unique=True
)
AGGREGATION = st.one_of(
    st.builds(
        lambda field, size: {"terms": {"field": field, "size": size}},
        st.sampled_from(["type", "tags", "views", "pub"]),
        st.integers(1, 4),
    ),
    st.builds(lambda keys: {"terms": {"field": "tags", "include": keys}}, KEYS),
    st.builds(lambda keys: {"terms": {"field": "type", "exclude": keys}}, KEYS),
    st.builds(
        lambda regex: {"terms": {"field": "tags", "include": regex}},
        st.sampled_from(["x", "[xy]", ".*", "w"]),
    ),
    st.builds(
        lambda keys: {
            "terms": {"field": "type"},
            "aggs": {"t": {"terms": {"field": "tags", "include": keys}}},
        },
        KEYS,
    ),
    st.sampled_from(
        [
            {"stats": {"field": "views"}},
            {"min": {"field": "created"}},
            {"max": {"field": "created"}},
            {"cardinality": {"field": "tags"}},
            {"range": {"field": "views", "ranges": [{"to": 100}, {"from": 100}]}},
            {"histogram": {"field": "views", "interval": 250}},
            {
                "date_histogram": {
                    "field": "period",
                    "calendar_interval": "year",
                    "format": "yyyy",
                }
            },
        ]
    ),
)
AGGREGATIONS = st.dictionaries(
    st.sampled_from(["a", "b", "c"]), AGGREGATION, min_size=1, max_size=3
)
QUERY = st.sampled_from(
    [
        {"match_all": {}},
        {"term": {"type": "article"}},
        {"terms": {"tags": ["x", "z"]}},
        {"range": {"views": {"gte": 100}}},
        {"bool": {"must_not": [{"term": {"pub": True}}]}},
        {"exists": {"field": "period"}},
    ]
)


@pytest.fixture(scope="module")
def index(paradedb_engine: Engine) -> Iterator[tuple[ParadeDBClient, str]]:
    """A client, and the table of its index (emptied for every example)."""
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    client = ParadeDBClient(paradedb_engine, schema)
    client.indices.create(index=INDEX, body=BODY)
    with paradedb_engine.connect() as conn:
        name = conn.execute(
            text(f"SELECT table_name FROM {quote_ident(schema)}._indices"),
        ).scalar_one()
    yield client, f"{quote_ident(schema)}.{quote_ident(name)}"
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))


def load(client: ParadeDBClient, table: str, docs: list[dict], writes: int) -> None:
    """Replace the index's documents, written in ``writes`` index segments."""
    with client.engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {table}"))
    chunk = max(1, -(-len(docs) // writes))
    with one_segment_per_write(client.engine):
        for start in range(0, len(docs), chunk):
            client.bulk(
                body=[
                    line
                    for i, doc in enumerate(docs[start : start + chunk], start)
                    for line in ({"index": {"_index": INDEX, "_id": str(i)}}, doc)
                ],
                refresh=True,
            )


def aggregate(
    client: ParadeDBClient, query: dict, aggs: dict, policy: FallbackPolicy, push: bool
) -> dict[str, Any]:
    client.fallback, client.aggregation_pushdown = policy, push
    try:
        body = {"size": 0, "query": query, "aggs": aggs}
        return client.search(index=INDEX, body=body)["aggregations"]
    finally:
        client.fallback, client.aggregation_pushdown = FallbackPolicy(), True


DATABASE = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])


@pytest.mark.paradedb
@DATABASE
@given(
    docs=documents(1, 9999),
    writes=st.integers(1, 4),
    query=QUERY,
    aggs=AGGREGATIONS,
)
@example(  # the null bucket (no type) cut off by size counted as other
    docs=[{}, {"type": "article"}, {"type": "book"}],
    writes=1,
    query={"match_all": {}},
    aggs={"a": {"terms": {"field": "type", "size": 1}}},
)
def test_paradedb_aggregations_equal_sql(
    index: tuple[ParadeDBClient, str],
    docs: list[dict],
    writes: int,
    query: dict,
    aggs: dict,
) -> None:
    client, table = index
    load(client, table, docs, writes)
    allow = FallbackPolicy(mode="allow")
    assert aggregate(client, query, aggs, allow, True) == aggregate(
        client, query, aggs, allow, False
    )


@pytest.mark.paradedb
@DATABASE
@given(
    docs=documents(1000, 2999),  # yearly buckets within the 5,000 limit
    writes=st.integers(1, 4),
    query=QUERY,
    aggs=AGGREGATIONS,
)
@example(  # no document has the field: ParadeDB leaves out the ranges
    docs=[{}],
    writes=1,
    query={"match_all": {}},
    aggs={"a": {"date_histogram": {"field": "period", "calendar_interval": "year"}}},
)
def test_supported_aggregations_stay_in_paradedb(
    index: tuple[ParadeDBClient, str],
    docs: list[dict],
    writes: int,
    query: dict,
    aggs: dict,
) -> None:
    client, table = index
    load(client, table, docs, writes)
    aggregate(client, query, aggs, FallbackPolicy(mode="error"), True)
