"""exists on text fields through the documents' field name list."""

from typing import Any

import pytest
from opensearchpy.exceptions import RequestError
from sqlalchemy import event
from test_search import BODY

from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.fallback import FallbackPolicy
from invenio_search_paradedb.mapping import field_names

pytestmark = pytest.mark.paradedb

DOCS = {
    "full": {"title": "Cats", "name": "Müller", "type": "article"},
    "empty": {"title": "", "type": "book"},  # an empty string exists
    "none": {"title": None, "type": "book"},
    "list": {"title": ["", "Dogs"]},
    "without": {"type": "dataset"},
}


def load(client: ParadeDBClient, index: str, settings: dict | None = None) -> None:
    body = {**BODY, "settings": {**BODY["settings"], **(settings or {})}}
    client.indices.create(index=index, body=body)
    for doc_id, doc in DOCS.items():
        client.index(index=index, id=doc_id, body=doc)
    client.indices.refresh(index=index)


def ids(client: ParadeDBClient, index: str, query: dict[str, Any]) -> list[str]:
    hits = client.search(index=index, body={"query": query, "size": 10})["hits"]
    return sorted(h["_id"] for h in hits["hits"])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        ("true", True),
        ("false", False),
        (None, False),
        (["a", "b"], ["a", "b"]),
        ("a, b", ["a", "b"]),
    ],
)
def test_setting(value: Any, expected: Any) -> None:
    settings = {"index": {"paradedb": {"field_names": value}}}
    assert field_names(settings) == expected


def test_exists_on_text_runs_in_paradedb(client: ParadeDBClient) -> None:
    load(client, "new")  # new indices list all text fields
    client.fallback = FallbackPolicy(mode="error")
    assert ids(client, "new", {"exists": {"field": "title"}}) == [
        "empty",
        "full",
        "list",
    ]
    assert ids(client, "new", {"exists": {"field": "name"}}) == ["full"]
    assert ids(client, "new", {"query_string": {"query": "title:*"}}) == [
        "empty",
        "full",
        "list",
    ]
    # the same documents as the SQL engine finds without the list
    load(client, "old", {"index.paradedb.field_names": False})
    client.fallback = FallbackPolicy()
    assert ids(client, "old", {"exists": {"field": "title"}}) == [
        "empty",
        "full",
        "list",
    ]


def test_existing_index_gets_the_list(client: ParadeDBClient) -> None:
    load(client, "old", {"index.paradedb.field_names": False})
    client.fallback = FallbackPolicy(mode="error")
    with pytest.raises(RequestError, match="query runs in SQL"):
        ids(client, "old", {"exists": {"field": "title"}})

    updates: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many) -> None:
        if statement.startswith("UPDATE"):
            updates.extend(p["id"] for p in parameters) if many else None

    event.listen(client.engine, "before_cursor_execute", capture)
    try:
        client.indices.put_settings(
            index="old", body={"index.paradedb.field_names": ["title"]}
        )
    finally:
        event.remove(client.engine, "before_cursor_execute", capture)
    # only the documents with a title are written again
    assert sorted(updates) == ["empty", "full", "list", "none"]
    assert ids(client, "old", {"exists": {"field": "title"}}) == [
        "empty",
        "full",
        "list",
    ]
    with pytest.raises(RequestError, match="query runs in SQL"):
        ids(client, "old", {"exists": {"field": "name"}})  # not listed


def test_field_names_command(client: ParadeDBClient) -> None:
    from flask import Flask
    from invenio_search import InvenioSearch

    from invenio_search_paradedb import InvenioSearchParadeDB
    from invenio_search_paradedb.cli import paradedb

    load(client, "old", {"index.paradedb.field_names": False})
    app = Flask("testapp")
    app.config.update(
        SEARCH_BACKEND="paradedb",
        SEARCH_PARADEDB_DATABASE_URI=client.engine.url.render_as_string(
            hide_password=False
        ),
        SEARCH_PARADEDB_SCHEMA=client.schema,
    )
    InvenioSearchParadeDB(app)
    InvenioSearch(app, entry_point_group_mappings=None)
    result = app.test_cli_runner().invoke(paradedb, ["field-names", "old"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "old: all text fields"
    client.fallback = FallbackPolicy(mode="error")
    assert ids(client, "old", {"exists": {"field": "name"}}) == ["full"]


def test_settings_reproject_in_batches_of_their_own(
    client: ParadeDBClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pg_search keeps a transaction's index changes in memory: a large
    index is re-projected a batch per transaction, not in one."""
    from invenio_search_paradedb import indices

    monkeypatch.setattr(indices, "REPROJECT_BATCH_SIZE", 2)
    load(client, "old", {"index.paradedb.field_names": False})
    commits_with_updates: list[int] = []
    updates = 0

    def on_update(conn, cursor, statement, parameters, context, many) -> None:
        nonlocal updates
        if statement.startswith("UPDATE") and "AND seq_no = %(seq_no)s" in statement:
            updates += 1  # documents, not the catalog

    def on_commit(conn) -> None:
        nonlocal updates
        if updates:
            commits_with_updates.append(updates)
            updates = 0

    event.listen(client.engine, "before_cursor_execute", on_update)
    event.listen(client.engine, "commit", on_commit)
    try:
        client.indices.put_settings(
            index="old", body={"index.paradedb.field_names": ["title"]}
        )
    finally:
        event.remove(client.engine, "before_cursor_execute", on_update)
        event.remove(client.engine, "commit", on_commit)
    # 4 documents with a title, 2 per batch: 2 transactions with one update
    assert commits_with_updates == [1, 1]
    client.fallback = FallbackPolicy(mode="error")
    assert ids(client, "old", {"exists": {"field": "title"}}) == [
        "empty",
        "full",
        "list",
    ]


def test_documents_written_meanwhile_get_the_list(
    client: ParadeDBClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document written with the old settings while the others are
    re-projected is re-projected once more after the switch."""
    from invenio_search_paradedb import indices

    monkeypatch.setattr(indices, "REPROJECT_BATCH_SIZE", 2)
    load(client, "old", {"index.paradedb.field_names": False})
    written = False

    def write_meanwhile(conn, cursor, statement, parameters, context, many) -> None:
        nonlocal written
        if "AND seq_no = %(seq_no)s" in statement and not written:
            written = True  # first batch: another writer, old settings
            client.index(index="old", id="late", body={"name": "Late"})
            client.index(index="old", id="full", body={"name": "Changed"})

    event.listen(client.engine, "before_cursor_execute", write_meanwhile)
    try:
        client.indices.put_settings(
            index="old", body={"index.paradedb.field_names": ["name"]}
        )
    finally:
        event.remove(client.engine, "before_cursor_execute", write_meanwhile)
    client.indices.refresh(index="old")
    client.fallback = FallbackPolicy(mode="error")
    # name is text only (title has a keyword subfield, exists found anyway)
    assert ids(client, "old", {"exists": {"field": "name"}}) == ["full", "late"]


def test_switch_waits_for_older_transactions(client: ParadeDBClient) -> None:
    """Transactions that started before the switch may still write with the
    old settings; the switch waits for them (here: gives up after 0.3 s)."""
    import time

    from sqlalchemy import text

    load(client, "old", {"index.paradedb.field_names": False})
    with client.engine.connect() as other:
        other.execute(text("SELECT 1"))  # an open transaction
        before = other.execute(text("SELECT clock_timestamp()")).scalar_one()
        start = time.monotonic()
        client.indices._wait_for_transactions(before=before, timeout=0.3)
        assert time.monotonic() - start >= 0.3
        other.rollback()
    start = time.monotonic()
    client.indices._wait_for_transactions(before=before, timeout=5)
    assert time.monotonic() - start < 1
