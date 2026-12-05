"""The ``indices.*`` API against a live ParadeDB."""

import json
from typing import Any

import pytest
from click.testing import CliRunner
from flask import Flask
from flask.cli import ScriptInfo
from invenio_search import InvenioSearch
from invenio_search.cli import index as index_cmd
from opensearch_dsl import Index
from opensearchpy.exceptions import NotFoundError, RequestError
from sqlalchemy import text

from invenio_search_paradedb import InvenioSearchParadeDB
from invenio_search_paradedb.client import ParadeDBClient

pytestmark = pytest.mark.paradedb

BODY: dict[str, Any] = {
    "settings": {
        "analysis": {
            "analyzer": {
                "accent": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "asciifolding"],
                }
            }
        }
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "title": {"type": "text", "analyzer": "accent"},
            "type": {"type": "keyword"},
            "year": {"type": "integer"},
            "custom_fields": {"type": "object", "properties": {}},
        },
    },
}


def _insert(client: ParadeDBClient, index: str, doc_id: str, doc: dict) -> None:
    """Store a document with its projections (until phase 3 adds ``index``)."""
    with client.catalog.begin() as conn:
        record = client.catalog.get_index(conn, index)
        layout = client.catalog.layout(record)
        projections, _ = layout.project(doc)
        columns = list(layout.columns)
        params = {
            c: json.dumps(projections[c]) if c in projections else None for c in columns
        }
        cols = ", ".join(f'"{c}"' for c in columns)
        vals = ", ".join(f"CAST(:{c} AS jsonb)" for c in columns)
        conn.execute(
            text(
                f"INSERT INTO {client.catalog.table(record.table_name)} "
                f"(id, doc, {cols}) VALUES (:id, CAST(:doc AS jsonb), {vals})"
            ),
            {"id": doc_id, "doc": json.dumps(doc), **params},
        )


def _search(client: ParadeDBClient, index: str, query: str) -> list[str]:
    """IDs matching a ParadeDB query expression (until phase 3 adds ``search``)."""
    with client.catalog.begin() as conn:
        record = client.catalog.get_index(conn, index)
        rows = conn.execute(
            text(
                f"SELECT id FROM {client.catalog.table(record.table_name)} "
                f"WHERE id @@@ {query} ORDER BY id"
            )
        )
        return [row.id for row in rows]


def test_create_get_delete(client: ParadeDBClient) -> None:
    response = client.indices.create(index="records-v1", body=BODY)
    assert response == {
        "acknowledged": True,
        "shards_acknowledged": True,
        "index": "records-v1",
    }
    assert client.indices.exists("records-v1")
    assert client.indices.exists(index="records-*")
    assert not client.indices.exists("nope")
    assert Index("records-v1", using=client).exists()

    got = client.indices.get("records-v1")["records-v1"]
    assert got["mappings"] == BODY["mappings"]
    assert got["aliases"] == {}
    assert got["settings"]["index"]["provided_name"] == "records-v1"
    assert "accent" in got["settings"]["index"]["analysis"]["analyzer"]

    assert client.indices.get_mapping(index="records-v1") == {
        "records-v1": {"mappings": BODY["mappings"]}
    }
    assert client.indices.refresh(index="records-v1")["_shards"]["failed"] == 0
    assert client.indices.flush(index="records-v1", wait_if_ongoing=True)

    assert client.indices.delete(index="records-v1") == {"acknowledged": True}
    assert not client.indices.exists("records-v1")


def test_create_errors(client: ParadeDBClient) -> None:
    client.indices.create(index="a", body=BODY)
    with pytest.raises(RequestError) as info:
        client.indices.create(index="a", body=BODY)
    assert info.value.error == "resource_already_exists_exception"
    assert info.value.info["error"]["reason"] == "index [a] already exists"
    # ignore=400 returns the error body instead (invenio index init --force)
    body = client.indices.create(index="a", body=BODY, ignore=[400])
    assert body["status"] == 400

    for bad in ("UPPER", "_x", "a b", "a*", ""):
        with pytest.raises(RequestError):
            client.indices.create(index=bad)


def test_not_found(client: ParadeDBClient) -> None:
    for call in (
        lambda: client.indices.delete(index="missing"),
        lambda: client.indices.get("missing"),
        lambda: client.indices.refresh(index="missing"),
        lambda: client.indices.get_alias(index="missing"),
    ):
        with pytest.raises(NotFoundError) as info:
            call()
        assert info.value.info["error"]["type"] == "index_not_found_exception"
    assert client.indices.delete(index="missing", ignore=404)["status"] == 404


def test_long_index_name(client: ParadeDBClient) -> None:
    name = "prefix-" + "x" * 80 + "-records-record-v7.0.0-1733330000"
    client.indices.create(index=name, body=BODY)
    _insert(client, name, "1", {"title": "Hello"})
    with client.catalog.begin() as conn:
        record = client.catalog.get_index(conn, name)
    assert len(record.table_name) <= 63
    assert client.indices.delete(index=name)


def test_aliases(client: ParadeDBClient) -> None:
    client.indices.create(index="rec-1", body=BODY)
    client.indices.create(index="rec-2", body=BODY)
    client.indices.put_alias(index="rec-1", name="rec", body={"is_write_index": True})
    client.indices.put_alias(index=["rec-2"], name="rec")

    assert client.indices.exists("rec")
    assert client.indices.exists_alias(name="rec")
    assert not client.indices.exists_alias(name="nope")
    assert client.indices.get_alias(index="rec") == {
        "rec-1": {"aliases": {"rec": {"is_write_index": True}}},
        "rec-2": {"aliases": {"rec": {}}},
    }
    assert client.indices.get_alias(name="rec")["rec-1"]["aliases"]["rec"]
    missing = client.indices.get_alias(name="nope", ignore=[404])
    assert missing["status"] == 404 and "error" in missing

    with pytest.raises(RequestError):  # one write index per alias
        client.indices.put_alias(
            index="rec-2", name="rec", body={"is_write_index": True}
        )
    with pytest.raises(RequestError):  # an alias cannot be deleted as an index
        client.indices.delete(index="rec")
    with pytest.raises(RequestError):  # alias and index names are one namespace
        client.indices.create(index="rec")
    with pytest.raises(RequestError):
        client.indices.put_alias(index="rec-1", name="rec-2")

    client.indices.update_aliases(
        body={
            "actions": [
                {"remove": {"index": "rec-1", "alias": "rec"}},
                {"add": {"indices": ["rec-1", "rec-2"], "alias": "rec-new"}},
            ]
        }
    )
    assert set(client.indices.get_alias(index="rec")) == {"rec-2"}
    assert set(client.indices.get_alias(index="rec-new")) == {"rec-1", "rec-2"}

    client.indices.delete_alias(index="rec-2", name="rec")
    assert not client.indices.exists_alias(name="rec")
    with pytest.raises(NotFoundError):
        client.indices.delete_alias(index="rec-2", name="rec")

    # deleting an index removes its alias memberships
    client.indices.delete(index="rec-1")
    assert set(client.indices.get_alias(index="rec-new")) == {"rec-2"}


def test_templates(client: ParadeDBClient) -> None:
    client.indices.put_template(
        name="stats",
        body={
            "index_patterns": ["events-stats-*"],
            "settings": BODY["settings"],
            "mappings": {"properties": {"timestamp": {"type": "date"}}},
            "aliases": {"events-stats": {}},
        },
    )
    client.cluster.put_component_template(
        name="logs-base",
        body={"template": {"mappings": {"properties": {"level": {"type": "keyword"}}}}},
    )
    client.indices.put_index_template(
        name="logs",
        body={
            "index_patterns": ["logs-*"],
            "composed_of": ["logs-base"],
            "template": {"mappings": {"properties": {"msg": {"type": "text"}}}},
            "data_stream": {},
        },
    )
    assert client.indices.exists_template(name="stats")
    assert client.indices.exists_index_template(name="logs")
    assert client.cluster.exists_component_template(name="logs-base")
    assert not client.indices.exists_template(name="nope")
    assert set(client.indices.get_template()) == {"stats"}
    assert client.indices.get_index_template(name="logs")["index_templates"][0][
        "index_template"
    ]["composed_of"] == ["logs-base"]

    client.indices.create(index="events-stats-record-view-2026-12")
    got = client.indices.get("events-stats")["events-stats-record-view-2026-12"]
    assert got["mappings"]["properties"]["timestamp"] == {"type": "date"}
    assert got["aliases"] == {"events-stats": {}}

    client.indices.create(
        index="logs-app", body={"mappings": {"properties": {"extra": {"type": "long"}}}}
    )
    props = client.indices.get_mapping(index="logs-app")["logs-app"]["mappings"][
        "properties"
    ]
    assert set(props) == {"level", "msg", "extra"}

    client.indices.delete_template(name="stats")
    client.indices.delete_index_template(name="logs")
    client.cluster.delete_component_template(name="logs-base")
    with pytest.raises(NotFoundError):
        client.indices.get_template(name="stats")


def test_put_mapping_reprojects(client: ParadeDBClient) -> None:
    client.indices.create(index="rec", body=BODY)
    _insert(client, "rec", "1", {"title": "Café", "type": "a", "custom_fields": {}})
    _insert(client, "rec", "2", {"title": "Tea", "type": "b"})
    # A custom field arrives later (invenio rdm-records custom-fields init) ...
    with pytest.raises(Exception, match="strict"):
        _insert(
            client, "rec", "3", {"title": "X", "custom_fields": {"cf:color": "red"}}
        )
    # ... so documents written before were stored without it; simulate that.
    with client.catalog.begin() as conn:
        record = client.catalog.get_index(conn, "rec")
        conn.execute(
            text(
                f"UPDATE {client.catalog.table(record.table_name)} SET doc = "
                """jsonb_set(doc, '{custom_fields}', '{"cf:color": "red"}') """
                "WHERE id = '1'"
            )
        )

    Index("rec", using=client).put_mapping(
        body={
            "properties": {
                "custom_fields": {
                    "properties": {
                        "cf:color": {"type": "keyword"},
                        "cf:notes": {"type": "text", "analyzer": "simple"},
                    }
                }
            }
        }
    )
    props = client.indices.get_mapping(index="rec")["rec"]["mappings"]["properties"]
    assert set(props["custom_fields"]["properties"]) == {"cf:color", "cf:notes"}
    assert _search(
        client, "rec", "paradedb.term('f_kw.custom_fields.cf:color', 'red')"
    ) == ["1"]
    # the new analyzer got its own column, and the BM25 index was rebuilt
    _insert(client, "rec", "4", {"custom_fields": {"cf:notes": "Green Tea"}})
    with client.catalog.begin() as conn:
        layout = client.catalog.layout(client.catalog.get_index(conn, "rec"))
    column = layout.fields["custom_fields.cf:notes"].column
    assert _search(
        client, "rec", f"paradedb.match('{column}.custom_fields.cf:notes', 'green')"
    ) == ["4"]
    # existing fields still work
    title = layout.fields["title"].index_field
    assert _search(client, "rec", f"paradedb.match('{title}', 'cafe')") == ["1"]

    field = client.indices.get_field_mapping(fields="custom_fields.*", index="rec")
    assert set(field["rec"]["mappings"]) == {
        "custom_fields.cf:color",
        "custom_fields.cf:notes",
    }

    with pytest.raises(RequestError):  # type change
        client.indices.put_mapping(
            index="rec", body={"properties": {"type": {"type": "long"}}}
        )


def test_put_settings(client: ParadeDBClient) -> None:
    client.indices.create(index="rec", body=BODY)
    client.indices.put_settings(index="rec", body={"index": {"refresh_interval": "-1"}})
    settings = client.indices.get_settings(index="rec")["rec"]["settings"]["index"]
    assert settings["refresh_interval"] == "-1"
    with pytest.raises(RequestError):
        client.indices.put_settings(index="rec", body={"analysis": {}})


def test_invenio_index_cli(paradedb_engine, schema: str) -> None:
    """``invenio index init/list/destroy`` from invenio-search, unchanged."""
    app = Flask("testapp")
    app.config.update(
        TESTING=True,
        SEARCH_BACKEND="paradedb",
        SEARCH_INDEX_PREFIX="test-",
        SEARCH_PARADEDB_DATABASE_URI=str(
            paradedb_engine.url.render_as_string(hide_password=False)
        ),
        SEARCH_PARADEDB_SCHEMA=schema,
    )
    InvenioSearchParadeDB(app)
    InvenioSearch(
        app, entry_point_group_mappings=None, entry_point_group_templates=None
    )
    state = app.extensions["invenio-search"]
    state.register_mappings("records", "mock_module.mappings")
    state.templates = state.register_templates("mock_module.templates")
    runner = CliRunner()
    obj = ScriptInfo(create_app=lambda: app)

    try:
        result = runner.invoke(index_cmd, ["init"], obj=obj)
        assert result.exit_code == 0, result.output
        with app.app_context():
            client = state.client
            assert client.indices.exists("test-records-record-v1.0.0")
            assert client.indices.exists("test-records")
            assert client.indices.exists_template(name="test-events-v1")
            state.flush_and_refresh("records")

            result = runner.invoke(index_cmd, ["init"], obj=obj)
            assert result.exit_code != 0  # already exists

            client.indices.create(index="test-events-stats-record-view-2026-12")
            assert client.indices.exists_alias(name="test-events-stats")

            state.update_mapping("records-record-v1.0.0")  # unchanged: no-op

        result = runner.invoke(index_cmd, ["destroy", "--yes-i-know"], obj=obj)
        assert result.exit_code == 0, result.output
        with app.app_context():
            assert not client.indices.exists("test-records")
            assert not client.indices.exists("test-records-record-v1.0.0")
    finally:
        with app.app_context():
            state.client.engine.dispose()


def test_records_search_v2(paradedb_engine, schema: str) -> None:
    """invenio-search's RecordsSearchV2 runs through the facade unchanged."""
    from invenio_search.api import RecordsSearchV2

    app = Flask("testapp")
    app.config.update(
        TESTING=True,
        SEARCH_BACKEND="paradedb",
        SEARCH_INDEX_PREFIX="test-",
        SEARCH_PARADEDB_DATABASE_URI=paradedb_engine.url.render_as_string(
            hide_password=False
        ),
        SEARCH_PARADEDB_SCHEMA=schema,
    )
    InvenioSearchParadeDB(app)
    InvenioSearch(
        app, entry_point_group_mappings=None, entry_point_group_templates=None
    )
    state = app.extensions["invenio-search"]
    state.register_mappings("records", "mock_module.mappings")
    with app.app_context():
        try:
            list(state.create())
            client = state.client
            client.index(
                index="test-records",
                id="1",
                body={"id": "1", "title": "Hello world", "created": "2026-01-01"},
                version=1,
                version_type="external_gte",
            )
            search = (
                RecordsSearchV2(index="records")
                .query("query_string", query="hello")
                .sort("-created")
                .extra(track_total_hits=True)
                .params(version=True)
            )
            response = search.execute()
            assert response.hits.total.value == 1
            assert response.hits[0].meta.version == 1
            assert response.hits[0].title == "Hello world"
            assert RecordsSearchV2(index="records").filter("term", id="2").count() == 0
        finally:
            state.client.engine.dispose()


def test_catalog_cache_across_clients(paradedb_engine, schema: str) -> None:
    """Two processes (clients) see each other's catalog changes."""
    a = ParadeDBClient(paradedb_engine, schema)
    b = ParadeDBClient(paradedb_engine, schema)
    a.indices.create(index="one", body=BODY)
    assert b.indices.exists("one")  # b loads and caches the catalog
    assert not b.indices.exists("two")
    a.indices.create(index="two", body=BODY)
    a.indices.put_alias(index="two", name="alias")
    assert b.indices.exists("two")
    assert set(b.indices.get_alias(index="alias")) == {"two"}
    a.indices.delete_alias(index="two", name="alias")
    assert not b.indices.exists_alias(name="alias")
    a.indices.delete(index="one")
    assert not b.indices.exists("one")


def test_catalog_cache_ignores_rolled_back_changes(client: ParadeDBClient) -> None:
    client.indices.create(index="one", body=BODY)
    with pytest.raises(RuntimeError):
        with client.catalog.begin() as conn:
            client.catalog.add_alias(conn, "ghost", "one")
            # read (and cache) the catalog inside the failing transaction
            assert any(a.alias == "ghost" for a in client.catalog.aliases(conn))
            raise RuntimeError("roll back")
    assert not client.indices.exists_alias(name="ghost")
    assert not client.indices.exists("ghost")


def test_responses_do_not_share_cached_mappings(client: ParadeDBClient) -> None:
    client.indices.create(index="one", body=BODY)
    got = client.indices.get_mapping(index="one")
    got["one"]["mappings"]["properties"].clear()
    assert (
        client.indices.get_mapping(index="one")["one"]["mappings"] == BODY["mappings"]
    )


SORTABLE = {
    "mappings": {
        "properties": {
            "created": {"type": "date"},
            "views": {"type": "long"},
            "title": {"type": "text", "fields": {"sort": {"type": "keyword"}}},
            "org": {"type": "nested", "properties": {"id": {"type": "keyword"}}},
        }
    }
}


def _columns(client: ParadeDBClient, index: str) -> dict[str, str]:
    with client.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = :s AND table_name = :t "
                "AND column_name LIKE 's\\_%'"
            ),
            {"s": client.schema, "t": index},
        )
        return {r.column_name: r.data_type for r in rows}


def _sorted_ids(client: ParadeDBClient, index: str, sort: Any) -> list[str]:
    hits = client.search(index=index, body={"sort": sort})["hits"]["hits"]
    return [h["_id"] for h in hits]


def test_sort_columns_from_client_default(client: ParadeDBClient) -> None:
    client.sort_fields = ["-created", "views", "title.sort", "org.id", "title", "nope"]
    client.indices.create(index="s", body=SORTABLE)
    settings = client.indices.get_settings(index="s")["s"]["settings"]["index"]
    assert settings["paradedb"]["sort_fields"] == client.sort_fields
    # nested, text and unmapped fields get no column
    assert sorted(_columns(client, "s").values()) == [
        "numeric",
        "text",
        "timestamp with time zone",
    ]


def test_sort_columns_added_by_put_settings(client: ParadeDBClient) -> None:
    """Existing indices get sort columns without re-indexing."""
    client.indices.create(index="s", body=SORTABLE)
    docs = {
        "a": {"created": ["2020-01-01", "2024-01-01T00:00:00.5"], "views": [5, 1]},
        "b": {"created": "2024-01-01T00:00:00", "views": 3},
        "c": {"title": "no dates"},
    }
    for doc_id, doc in docs.items():
        client.index(index="s", id=doc_id, body=doc)
    sorts = [[{"created": "desc"}], [{"views": "asc"}], [{"views": "desc"}]]
    before = [_sorted_ids(client, "s", sort) for sort in sorts]
    assert before == [["a", "b", "c"], ["a", "b", "c"], ["a", "b", "c"]]

    client.indices.put_settings(
        index="s", body={"index.paradedb.sort_fields": ["-created", "views", "-views"]}
    )
    assert len(_columns(client, "s")) == 3
    assert [_sorted_ids(client, "s", sort) for sort in sorts] == before
    client.index(index="s", id="d", body={"created": "2030-01-01", "views": 0})
    assert _sorted_ids(client, "s", [{"created": "desc"}])[0] == "d"


def test_sort_column_added_by_put_mapping(client: ParadeDBClient) -> None:
    """Fields added later (custom fields) get their listed sort column."""
    body = {**SORTABLE, "settings": {"index.paradedb.sort_fields": ["-cited"]}}
    client.indices.create(index="s", body=body)
    client.index(index="s", id="a", body={"views": 1})
    assert _columns(client, "s") == {}
    client.indices.put_mapping(
        index="s", body={"properties": {"cited": {"type": "long"}}}
    )
    assert list(_columns(client, "s").values()) == ["numeric"]
    client.index(index="s", id="b", body={"cited": 7})
    assert _sorted_ids(client, "s", [{"cited": "desc"}]) == ["b", "a"]
