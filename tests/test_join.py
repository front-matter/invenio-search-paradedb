"""Join queries (has_child, has_parent, parent_id) as invenio-requests uses them."""

import pytest
from opensearchpy import helpers

from invenio_search_paradedb.client import ParadeDBClient

pytestmark = pytest.mark.paradedb

BODY = {
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "request_id": {"type": "keyword"},
            "content": {"type": "text"},
            "created": {"type": "date"},
            "parent_id": {"type": "keyword"},
            "parent_child": {"type": "join", "relations": {"parent": "child"}},
        },
    }
}


@pytest.fixture
def events(client: ParadeDBClient) -> ParadeDBClient:
    client.indices.create(index="requestevents", body=BODY)
    docs = {
        "c1": {"request_id": "r1", "content": "first comment", "created": "2026-01-01"},
        "c2": {
            "request_id": "r1",
            "content": "second comment",
            "created": "2026-01-02",
        },
        "c3": {"request_id": "r2", "content": "other request", "created": "2026-01-03"},
    }
    for doc in docs.values():
        doc["parent_child"] = {"name": "parent"}
    replies = {
        "a1": ("c1", "reply one", "2026-02-01"),
        "a2": ("c1", "reply two", "2026-02-02"),
        "a3": ("c1", "reply three", "2026-02-03"),
        "b1": ("c2", "lonely reply", "2026-02-04"),
    }
    for reply_id, (parent, content, created) in replies.items():
        docs[reply_id] = {
            "request_id": "r1",
            "content": content,
            "created": created,
            "parent_id": parent,
            "parent_child": {"name": "child", "parent": parent},
        }
    helpers.bulk(
        client,
        [{"_index": "requestevents", "_id": i, "_source": d} for i, d in docs.items()],
    )
    return client


def ids(client: ParadeDBClient, query: dict, **body) -> list[str]:
    hits = client.search(index="requestevents", body={"query": query, **body})["hits"][
        "hits"
    ]
    return sorted(h["_id"] for h in hits)


def test_has_child(events: ParadeDBClient) -> None:
    assert ids(
        events, {"has_child": {"type": "child", "query": {"match_all": {}}}}
    ) == ["c1", "c2"]
    assert ids(
        events,
        {"has_child": {"type": "child", "query": {"match": {"content": "lonely"}}}},
    ) == ["c2"]
    assert ids(
        events,
        {"has_child": {"type": "child", "query": {"match_all": {}}, "min_children": 2}},
    ) == ["c1"]
    assert (
        ids(events, {"has_child": {"type": "nope", "query": {"match_all": {}}}}) == []
    )


def test_has_parent_and_parent_id(events: ParadeDBClient) -> None:
    query = {
        "has_parent": {
            "parent_type": "parent",
            "query": {"match": {"content": "second"}},
        }
    }
    assert ids(events, query) == ["b1"]
    assert ids(events, {"parent_id": {"type": "child", "id": "c1"}}) == [
        "a1",
        "a2",
        "a3",
    ]


def test_requests_timeline_with_inner_hits(events: ParadeDBClient) -> None:
    """invenio_requests' events service: parents with a preview of replies."""
    query = {
        "bool": {
            "must": [{"term": {"request_id": "r1"}}],
            "must_not": [{"exists": {"field": "parent_id"}}],
            "should": [
                {
                    "has_child": {
                        "type": "child",
                        "query": {"match_all": {}},
                        "score_mode": "none",
                        "inner_hits": {
                            "name": "replies_preview",
                            "size": 2,
                            "sort": [{"created": "desc"}],
                        },
                    }
                }
            ],
            "minimum_should_match": 0,
        }
    }
    response = events.search(
        index="requestevents", body={"query": query, "sort": ["created"]}
    )
    hits = response["hits"]["hits"]
    assert [h["_id"] for h in hits] == ["c1", "c2"]
    preview = hits[0]["inner_hits"]["replies_preview"]["hits"]
    assert preview["total"] == {"value": 3, "relation": "eq"}
    assert [h["_id"] for h in preview["hits"]] == ["a3", "a2"]
    assert preview["hits"][0]["_source"]["content"] == "reply three"
    assert [
        h["_id"] for h in hits[1]["inner_hits"]["replies_preview"]["hits"]["hits"]
    ] == ["b1"]
