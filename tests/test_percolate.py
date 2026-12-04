"""The ``percolate`` query as invenio-oaiserver uses it for OAI-PMH sets."""

import pytest
from opensearchpy import helpers

from invenio_search_paradedb.client import ParadeDBClient

pytestmark = pytest.mark.paradedb

BODY = {
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "title": {"type": "text"},
            "type": {"type": "keyword"},
            "communities": {"type": "keyword"},
        },
    }
}
RECORDS = [
    {"title": "Deep learning", "type": "article", "communities": ["c1"]},
    {"title": "Cats", "type": "dataset", "communities": ["c2"]},
    {"title": "Learning cats", "type": "article", "communities": ["c1", "c2"]},
]


@pytest.fixture
def oai(client: ParadeDBClient) -> ParadeDBClient:
    client.indices.create(index="rdmrecords-records-record-v7.0.0", body=BODY)
    client.indices.put_alias(
        index="rdmrecords-records-record-v7.0.0", name="rdmrecords-records"
    )
    # invenio_oaiserver.percolator._build_percolator_index_name
    client.indices.put_mapping(
        index="rdmrecords-records-record-v7.0.0",
        body={"properties": {"query": {"type": "percolator"}}},
    )
    sets = {
        "articles": {"query_string": {"query": "type:article"}},
        "c2": {"term": {"communities": "c2"}},
        "learning": {"match": {"title": "learning"}},
        "none": {"term": {"type": "book"}},
    }
    for spec, query in sets.items():
        client.index(
            index="rdmrecords-records-record-v7.0.0",
            id=f"oaiset-{spec}",
            body={"query": query},
        )
    client.index(index="rdmrecords-records", id="r1", body=RECORDS[0])
    return client


def sets_search_all(client: ParadeDBClient, records: list[dict]) -> list[list[str]]:
    """invenio_oaiserver.percolator.sets_search_all, verbatim in spirit."""
    query = {
        "query": {
            "bool": {"must": [{"percolate": {"field": "query", "documents": records}}]}
        }
    }
    record_sets: list[list[str]] = [[] for _ in records]
    for hit in helpers.scan(
        client, index="rdmrecords-records-record-v7.0.0", query=query, scroll="1m"
    ):
        if hit["_id"].startswith("oaiset-"):
            for slot in hit.get("fields", {}).get("_percolator_document_slot", []):
                record_sets[slot].append(hit["_id"][len("oaiset-") :])
    return [sorted(s) for s in record_sets]


def test_sets_for_records(oai: ParadeDBClient) -> None:
    assert sets_search_all(oai, RECORDS) == [
        ["articles", "learning"],
        ["c2"],
        ["articles", "c2", "learning"],
    ]
    assert sets_search_all(oai, [{"title": "Nothing", "type": "image"}]) == [[]]


def test_percolation_leaves_no_trace(oai: ParadeDBClient) -> None:
    sets_search_all(oai, RECORDS)
    response = oai.search(index="rdmrecords-records", body={"size": 100})
    ids = sorted(h["_id"] for h in response["hits"]["hits"])
    assert ids == [
        "oaiset-articles",
        "oaiset-c2",
        "oaiset-learning",
        "oaiset-none",
        "r1",
    ]


def test_percolate_by_index_and_id_and_with_ids(oai: ParadeDBClient) -> None:
    query = {
        "bool": {
            "must": [
                {
                    "percolate": {
                        "field": "query",
                        "index": "rdmrecords-records",
                        "id": "r1",
                    }
                },
                {"ids": {"values": ["oaiset-learning", "oaiset-c2"]}},
            ]
        }
    }
    response = oai.search(
        index="rdmrecords-records-record-v7.0.0", body={"query": query}
    )
    hits = response["hits"]["hits"]
    assert [h["_id"] for h in hits] == ["oaiset-learning"]
    assert hits[0]["fields"] == {"_percolator_document_slot": [0]}


def test_invalid_documents_match_nothing(oai: ParadeDBClient) -> None:
    # strict mapping: an unknown field makes the document unindexable
    assert sets_search_all(oai, [{"unknown": 1}]) == [[]]
