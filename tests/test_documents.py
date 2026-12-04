"""Document APIs against a live ParadeDB."""

import pytest
from opensearchpy import helpers
from opensearchpy.exceptions import ConflictError, NotFoundError, RequestError

from invenio_search_paradedb.client import ParadeDBClient

pytestmark = pytest.mark.paradedb

BODY = {
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "title": {"type": "text"},
            "type": {"type": "keyword"},
            "views": {"type": "integer"},
            "meta": {"type": "object", "dynamic": "true"},
        },
    }
}


@pytest.fixture
def rec(client: ParadeDBClient) -> ParadeDBClient:
    client.indices.create(index="rec-v1", body=BODY)
    client.indices.put_alias(index="rec-v1", name="rec")
    return client


def test_index_get_delete(rec: ParadeDBClient) -> None:
    response = rec.index(index="rec", id="1", body={"title": "Hello", "views": 1})
    assert response["result"] == "created"
    assert response["_index"] == "rec-v1"
    assert response["_version"] == 1
    assert (
        rec.index(index="rec", id="1", body={"title": "Again"})["result"] == "updated"
    )

    doc = rec.get(index="rec", id="1")
    assert doc["found"] and doc["_version"] == 2
    assert doc["_source"] == {"title": "Again"}
    assert rec.get(index="rec", id="1", _source_includes="views")["_source"] == {}
    assert "_source" not in rec.get(index="rec", id="1", _source=False)
    assert rec.exists(index="rec", id="1")

    with pytest.raises(NotFoundError) as info:
        rec.get(index="rec", id="nope")
    assert info.value.info["found"] is False
    assert not rec.exists(index="rec", id="nope")

    assert rec.delete(index="rec", id="1")["result"] == "deleted"
    with pytest.raises(NotFoundError):
        rec.delete(index="rec", id="1")
    assert rec.delete(index="rec", id="1", ignore=404)["result"] == "not_found"


def test_auto_id(rec: ParadeDBClient) -> None:
    response = rec.index(index="rec", body={"title": "x"})
    assert len(response["_id"]) == 20
    assert rec.get(index="rec", id=response["_id"])["found"]


def test_external_versioning(rec: ParadeDBClient) -> None:
    """invenio-indexer writes with version_type=external_gte."""
    kw = {"index": "rec", "id": "r", "version_type": "external_gte"}
    assert rec.index(body={"title": "v5"}, version=5, **kw)["_version"] == 5
    assert rec.index(body={"title": "v5 again"}, version=5, **kw)["result"] == "updated"
    with pytest.raises(ConflictError) as info:
        rec.index(body={"title": "v4"}, version=4, **kw)
    assert info.value.error == "version_conflict_engine_exception"
    assert rec.get(index="rec", id="r")["_source"]["title"] == "v5 again"

    # external (not gte) rejects equal versions
    with pytest.raises(ConflictError):
        rec.index(
            body={"title": "x"}, version=5, index="rec", id="r", version_type="external"
        )
    # deletes are versioned too
    with pytest.raises(ConflictError):
        rec.delete(index="rec", id="r", version=3, version_type="external_gte")
    assert rec.delete(index="rec", id="r", version=6, version_type="external_gte")


def test_create_and_seq_no(rec: ParadeDBClient) -> None:
    first = rec.create(index="rec", id="c", body={"title": "x"})
    assert first["result"] == "created"
    with pytest.raises(ConflictError):
        rec.create(index="rec", id="c", body={"title": "y"})
    with pytest.raises(ConflictError):
        rec.index(index="rec", id="c", body={"title": "y"}, op_type="create")
    rec.index(
        index="rec",
        id="c",
        body={"title": "z"},
        if_seq_no=first["_seq_no"],
        if_primary_term=1,
    )
    with pytest.raises(ConflictError):  # stale seq_no
        rec.index(
            index="rec",
            id="c",
            body={"title": "w"},
            if_seq_no=first["_seq_no"],
            if_primary_term=1,
        )
    with pytest.raises(RequestError):  # internal versions are not for OCC
        rec.index(index="rec", id="c", body={"title": "w"}, version=1)


def test_update(rec: ParadeDBClient) -> None:
    rec.index(index="rec", id="u", body={"title": "a", "meta": {"x": "1"}})
    response = rec.update(index="rec", id="u", body={"doc": {"meta": {"y": "2"}}})
    assert response["result"] == "updated"
    assert rec.get(index="rec", id="u")["_source"] == {
        "title": "a",
        "meta": {"x": "1", "y": "2"},
    }
    assert (
        rec.update(index="rec", id="u", body={"doc": {"title": "a"}})["result"]
        == "noop"
    )
    with pytest.raises(NotFoundError):
        rec.update(index="rec", id="missing", body={"doc": {"title": "x"}})
    upsert = rec.update(
        index="rec", id="new", body={"doc": {"title": "n"}, "doc_as_upsert": True}
    )
    assert upsert["result"] == "created"


def test_strict_mapping_and_dynamic_fields(rec: ParadeDBClient) -> None:
    with pytest.raises(RequestError) as info:
        rec.index(index="rec", id="1", body={"unknown": 1})
    assert info.value.error == "strict_dynamic_mapping_exception"
    with pytest.raises(RequestError):
        rec.index(index="rec", id="1", body={"views": "many"})

    rec.index(index="rec", id="1", body={"meta": {"color": "red", "n": 3}})
    props = rec.indices.get_mapping(index="rec")["rec-v1"]["mappings"]["properties"]
    assert props["meta"]["properties"]["n"] == {"type": "long"}
    assert props["meta"]["properties"]["color"]["type"] == "text"
    hits = rec.search(
        index="rec", body={"query": {"term": {"meta.color.keyword": "red"}}}
    )
    assert [h["_id"] for h in hits["hits"]["hits"]] == ["1"]


def test_bulk(rec: ParadeDBClient) -> None:
    rec.index(
        index="rec",
        id="v",
        body={"title": "v"},
        version=10,
        version_type="external_gte",
    )
    actions = [
        {"_index": "rec", "_id": "1", "_source": {"title": "one"}},
        {
            "_op_type": "create",
            "_index": "rec",
            "_id": "2",
            "_source": {"title": "two"},
        },
        {
            "_op_type": "create",
            "_index": "rec",
            "_id": "2",
            "_source": {"title": "dup"},
        },
        {"_index": "rec", "_id": "3", "_source": {"bad": "field"}},
        {
            "_index": "rec",
            "_id": "v",
            "_version": 9,
            "_version_type": "external_gte",
            "_source": {"title": "old"},
        },
        {"_op_type": "update", "_index": "rec", "_id": "1", "doc": {"views": 5}},
        {"_op_type": "delete", "_index": "rec", "_id": "2"},
        {"_op_type": "delete", "_index": "rec", "_id": "never"},
    ]
    ok, errors = helpers.bulk(rec, actions, raise_on_error=False)
    statuses = {
        (next(iter(e)), next(iter(e.values()))["_id"]): next(iter(e.values()))["status"]
        for e in errors
    }
    assert statuses == {
        ("create", "2"): 409,
        ("index", "3"): 400,
        ("index", "v"): 409,
        ("delete", "never"): 404,
    }
    assert ok == 4
    assert rec.get(index="rec", id="1")["_source"] == {"title": "one", "views": 5}
    assert not rec.exists(index="rec", id="2")
    assert rec.get(index="rec", id="v")["_source"]["title"] == "v"

    raw = rec.bulk(
        body='{"index": {"_index": "rec", "_id": "n"}}\n{"title": "ndjson"}\n'
    )
    assert raw["errors"] is False
    assert raw["items"][0]["index"]["status"] == 201


def test_write_to_missing_index_uses_templates(client: ParadeDBClient) -> None:
    client.indices.put_template(
        name="events",
        body={
            "index_patterns": ["events-stats-*"],
            "mappings": {
                "properties": {
                    "timestamp": {"type": "date"},
                    "recid": {"type": "keyword"},
                }
            },
            "aliases": {"events-stats": {}},
        },
    )
    helpers.bulk(
        client,
        [
            {
                "_index": "events-stats-record-view-2026-12",
                "_id": "e1",
                "_source": {"timestamp": "2026-12-01T10:00:00", "recid": "r1"},
            },
            {
                "_index": "events-stats-record-view-2026-11",
                "_id": "e2",
                "_source": {"timestamp": "2026-11-01T10:00:00", "recid": "r1"},
            },
        ],
    )
    assert client.indices.exists("events-stats-record-view-2026-12")
    hits = client.search(
        index="events-stats", body={"query": {"term": {"recid": "r1"}}}
    )
    assert hits["hits"]["total"]["value"] == 2


def test_alias_write_index(client: ParadeDBClient) -> None:
    client.indices.create(index="a-1", body=BODY)
    client.indices.create(index="a-2", body=BODY)
    client.indices.put_alias(index="a-1,a-2", name="a")
    with pytest.raises(RequestError):
        client.index(index="a", id="1", body={"title": "x"})
    client.indices.put_alias(index="a-2", name="a", body={"is_write_index": True})
    assert client.index(index="a", id="1", body={"title": "x"})["_index"] == "a-2"
    with pytest.raises(RequestError):  # get through a multi-index alias
        client.get(index="a", id="1")


def test_mget(rec: ParadeDBClient) -> None:
    rec.index(index="rec", id="1", body={"title": "one", "views": 1})
    docs = rec.mget(index="rec", body={"ids": ["1", "2"]})["docs"]
    assert [d["found"] for d in docs] == [True, False]
    docs = rec.mget(
        body={"docs": [{"_index": "rec", "_id": "1", "_source": ["views"]}]}
    )["docs"]
    assert docs[0]["_source"] == {"views": 1}


def test_ids_with_punctuation(rec: ParadeDBClient) -> None:
    """Ids are matched as a whole (RDM ids look like "abcd-1234")."""
    for doc_id in ("abcd-1234", "with space", "oaiset-c:2"):
        rec.index(index="rec", id=doc_id, body={"title": doc_id})
    queries = [
        {"ids": {"values": ["abcd-1234", "oaiset-c:2"]}},
        {"terms": {"_id": ["abcd-1234", "oaiset-c:2"]}},
        {
            "bool": {
                "should": [
                    {"term": {"_id": "abcd-1234"}},
                    {"term": {"_id": "oaiset-c:2"}},
                ]
            }
        },
    ]
    for query in queries:
        hits = rec.search(index="rec", body={"query": query})["hits"]["hits"]
        assert sorted(h["_id"] for h in hits) == ["abcd-1234", "oaiset-c:2"], query
    hits = rec.search(index="rec", body={"query": {"ids": {"values": ["abcd"]}}})
    assert hits["hits"]["hits"] == []


def test_bodies_are_serialized_like_opensearch_py(rec: ParadeDBClient) -> None:
    """UUIDs, dates and Decimals are accepted, as opensearch-py's serializer does."""
    import uuid
    from datetime import date
    from decimal import Decimal

    doc_id = uuid.uuid4()
    rec.index(
        index="rec",
        id=str(doc_id),
        body={
            "title": "x",
            "type": doc_id,
            "views": Decimal("3"),
            "meta": {"d": date(2020, 1, 2)},
        },
    )
    hits = rec.search(
        index="rec", body={"query": {"term": {"type": doc_id}}}, scroll="1m"
    )
    assert [h["_id"] for h in hits["hits"]["hits"]] == [str(doc_id)]
    assert rec.get(index="rec", id=str(doc_id))["_source"]["meta"] == {
        "d": "2020-01-02"
    }


def test_seq_no_and_index_order(rec: ParadeDBClient) -> None:
    """_seq_no grows per index; equal scores come back in index order."""
    seq = [rec.index(index="rec", id=i, body={"type": "x"})["_seq_no"] for i in "cab"]
    assert seq == sorted(seq) and len(set(seq)) == 3

    def order() -> list[str]:
        hits = rec.search(index="rec", body={"query": {"term": {"type": "x"}}})
        return [h["_id"] for h in hits["hits"]["hits"]]

    assert order() == ["c", "a", "b"]
    assert rec.index(index="rec", id="c", body={"type": "x"})["_seq_no"] > seq[-1]
    assert order() == ["a", "b", "c"]  # re-indexed documents move to the end
    assert rec.get(index="rec", id="c")["_seq_no"] > seq[-1]
